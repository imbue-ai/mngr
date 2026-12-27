"""Unit tests for claude_config.py."""

import copy
import json
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from inline_snapshot import snapshot

from imbue.mngr.utils.testing import FAILED_TURN_END_LINE
from imbue.mngr_claude.claude_config import COMPACTING_MARKER_FILENAME
from imbue.mngr_claude.claude_config import ClaudeDirectoryNotTrustedError
from imbue.mngr_claude.claude_config import ClaudeEffortCalloutNotDismissedError
from imbue.mngr_claude.claude_config import ClaudeSettingsQueryError
from imbue.mngr_claude.claude_config import ClaudeSettingsSource
from imbue.mngr_claude.claude_config import GET_SETTINGS_REQUEST_ID
from imbue.mngr_claude.claude_config import HOOK_BACKGROUND_TASK_NAME_PREFIX
from imbue.mngr_claude.claude_config import LAST_COMPACTION_FILENAME
from imbue.mngr_claude.claude_config import MAIN_SESSION_ONLY_GUARD
from imbue.mngr_claude.claude_config import SESSION_GUARD
from imbue.mngr_claude.claude_config import acknowledge_cost_threshold
from imbue.mngr_claude.claude_config import add_claude_trust_for_path
from imbue.mngr_claude.claude_config import auto_dismiss_claude_dialogs
from imbue.mngr_claude.claude_config import build_credential_sync_hooks_config
from imbue.mngr_claude.claude_config import build_mngr_hook_configs_for_options
from imbue.mngr_claude.claude_config import build_permission_auto_allow_hooks_config
from imbue.mngr_claude.claude_config import build_readiness_hooks_config
from imbue.mngr_claude.claude_config import check_claude_dialogs_dismissed
from imbue.mngr_claude.claude_config import check_effort_callout_dismissed
from imbue.mngr_claude.claude_config import check_source_directory_trusted
from imbue.mngr_claude.claude_config import disable_lsp_recommendations
from imbue.mngr_claude.claude_config import dismiss_effort_callout
from imbue.mngr_claude.claude_config import encode_claude_project_dir_name
from imbue.mngr_claude.claude_config import ensure_chat_cancel_tap_keybinding
from imbue.mngr_claude.claude_config import find_project_config
from imbue.mngr_claude.claude_config import find_user_config_in_isolated_mode
from imbue.mngr_claude.claude_config import find_user_config_in_unisolated_mode
from imbue.mngr_claude.claude_config import fold_hook_configs
from imbue.mngr_claude.claude_config import get_claude_config_dir
from imbue.mngr_claude.claude_config import get_user_claude_config_dir
from imbue.mngr_claude.claude_config import has_credential_sync_hook
from imbue.mngr_claude.claude_config import has_mngr_hook_entry
from imbue.mngr_claude.claude_config import has_permission_auto_allow_hook
from imbue.mngr_claude.claude_config import is_mngr_hook_entry
from imbue.mngr_claude.claude_config import is_source_directory_trusted
from imbue.mngr_claude.claude_config import is_tap_binding_active
from imbue.mngr_claude.claude_config import mark_claude_agent_idle
from imbue.mngr_claude.claude_config import parse_settings_sources
from imbue.mngr_claude.claude_config import rebuild_hooks_keeping_agent_options
from imbue.mngr_claude.claude_config import remove_claude_trust_for_path
from imbue.mngr_claude.claude_config import resolve_shared_claude_config_dir
from imbue.mngr_claude.testing import build_get_settings_answer_line


def test_find_project_config_exact_match() -> None:
    """Test that find_project_config finds exact match."""
    projects = {
        "/Users/test/project1": {"allowedTools": ["bash"], "hasTrustDialogAccepted": True},
        "/Users/test/project2": {"allowedTools": [], "hasTrustDialogAccepted": False},
    }
    result = find_project_config(projects, Path("/Users/test/project1"))
    assert result == {"allowedTools": ["bash"], "hasTrustDialogAccepted": True}


def test_find_project_config_ancestor_match() -> None:
    """Test that find_project_config finds closest ancestor."""
    projects = {
        "/Users/test/project": {"allowedTools": ["bash"], "hasTrustDialogAccepted": True},
    }
    # Search for a subdirectory
    result = find_project_config(projects, Path("/Users/test/project/src/components"))
    assert result == {"allowedTools": ["bash"], "hasTrustDialogAccepted": True}


def test_find_project_config_no_match() -> None:
    """Test that find_project_config returns None when no match."""
    projects = {
        "/Users/test/project1": {"allowedTools": ["bash"], "hasTrustDialogAccepted": True},
    }
    result = find_project_config(projects, Path("/Users/other/project"))
    assert result is None


def test_find_project_config_empty_projects() -> None:
    """Test that find_project_config returns None for empty projects."""
    result = find_project_config({}, Path("/Users/test/project"))
    assert result is None


def test_check_source_directory_trusted_succeeds_when_trusted(tmp_path: Path) -> None:
    """Test that check_source_directory_trusted passes when directory is trusted."""
    config_file = find_user_config_in_isolated_mode()
    source_path = tmp_path / "source"
    source_path.mkdir()

    config = {
        "projects": {
            str(source_path): {"allowedTools": ["bash"], "hasTrustDialogAccepted": True},
        }
    }
    config_file.write_text(json.dumps(config, indent=2))

    # Should not raise
    check_source_directory_trusted(config_file, source_path)


def test_check_source_directory_trusted_succeeds_for_subdirectory(tmp_path: Path) -> None:
    """Test that check_source_directory_trusted passes for subdirectory of trusted path."""
    config_file = find_user_config_in_isolated_mode()
    project_root = tmp_path / "project"
    source_path = project_root / "src" / "components"
    project_root.mkdir()
    source_path.mkdir(parents=True)

    config = {
        "projects": {
            str(project_root): {"allowedTools": ["bash"], "hasTrustDialogAccepted": True},
        }
    }
    config_file.write_text(json.dumps(config, indent=2))

    # Should not raise - subdirectory inherits trust from ancestor
    check_source_directory_trusted(config_file, source_path)


def test_check_source_directory_trusted_raises_when_not_trusted(tmp_path: Path) -> None:
    """Test that check_source_directory_trusted raises when hasTrustDialogAccepted=false."""
    config_file = find_user_config_in_isolated_mode()
    source_path = tmp_path / "source"
    source_path.mkdir()

    config = {
        "projects": {
            str(source_path): {"allowedTools": ["bash"], "hasTrustDialogAccepted": False},
        }
    }
    config_file.write_text(json.dumps(config, indent=2))

    with pytest.raises(ClaudeDirectoryNotTrustedError) as exc_info:
        check_source_directory_trusted(config_file, source_path)

    assert str(source_path) in str(exc_info.value)


def test_check_source_directory_trusted_raises_when_no_config_file(tmp_path: Path) -> None:
    """Test that check_source_directory_trusted raises when ~/.claude.json doesn't exist."""
    source_path = tmp_path / "source"
    source_path.mkdir()

    # Config file doesn't exist (HOME points to tmp_path via autouse fixture)

    with pytest.raises(ClaudeDirectoryNotTrustedError):
        check_source_directory_trusted(find_user_config_in_isolated_mode(), source_path)


def test_check_source_directory_trusted_raises_when_empty_config(tmp_path: Path) -> None:
    """Test that check_source_directory_trusted raises when config file is empty."""
    config_file = find_user_config_in_isolated_mode()
    source_path = tmp_path / "source"
    source_path.mkdir()

    config_file.write_text("")

    with pytest.raises(ClaudeDirectoryNotTrustedError):
        check_source_directory_trusted(config_file, source_path)


def test_check_source_directory_trusted_raises_when_not_in_projects(tmp_path: Path) -> None:
    """Test that check_source_directory_trusted raises when source not in projects."""
    config_file = find_user_config_in_isolated_mode()
    source_path = tmp_path / "source"
    source_path.mkdir()

    config = {"projects": {"/other/project": {"allowedTools": [], "hasTrustDialogAccepted": True}}}
    config_file.write_text(json.dumps(config, indent=2))

    with pytest.raises(ClaudeDirectoryNotTrustedError):
        check_source_directory_trusted(config_file, source_path)


def test_check_source_directory_trusted_raises_when_trust_field_missing(tmp_path: Path) -> None:
    """Test that check_source_directory_trusted raises when hasTrustDialogAccepted is missing."""
    config_file = find_user_config_in_isolated_mode()
    source_path = tmp_path / "source"
    source_path.mkdir()

    config = {
        "projects": {
            str(source_path): {"allowedTools": ["bash"]},
        }
    }
    config_file.write_text(json.dumps(config, indent=2))

    with pytest.raises(ClaudeDirectoryNotTrustedError):
        check_source_directory_trusted(config_file, source_path)


def test_check_source_directory_trusted_raises_json_error_for_invalid_json() -> None:
    """Test that check_source_directory_trusted lets JSONDecodeError bubble up."""
    config_file = find_user_config_in_isolated_mode()

    config_file.write_text("{ invalid json }")

    with pytest.raises(json.JSONDecodeError):
        check_source_directory_trusted(config_file, Path("/some/path"))


# Tests for add_claude_trust_for_path


def test_add_claude_trust_creates_config_when_none_exists(tmp_path: Path) -> None:
    """Test that add_claude_trust_for_path creates ~/.claude.json if it doesn't exist."""
    source_path = tmp_path / "source"
    source_path.mkdir()

    # HOME points to a test-isolated temp dir (autouse setup_test_mngr_env)
    config_file = find_user_config_in_isolated_mode()
    assert not config_file.exists()

    add_claude_trust_for_path(config_file, source_path)

    assert config_file.exists()
    config = json.loads(config_file.read_text())
    assert config["projects"][str(source_path)]["hasTrustDialogAccepted"] is True


def test_add_claude_trust_adds_entry_to_existing_config(tmp_path: Path) -> None:
    """Test that add_claude_trust_for_path adds entry to existing config."""
    config_file = find_user_config_in_isolated_mode()
    source_path = tmp_path / "source"
    source_path.mkdir()

    # Create config with another project
    config = {"projects": {"/other/project": {"allowedTools": [], "hasTrustDialogAccepted": True}}}
    config_file.write_text(json.dumps(config, indent=2))

    add_claude_trust_for_path(config_file, source_path)

    updated = json.loads(config_file.read_text())
    # New entry added
    assert updated["projects"][str(source_path)]["hasTrustDialogAccepted"] is True
    # Existing entry preserved
    assert "/other/project" in updated["projects"]


def test_add_claude_trust_is_noop_when_already_trusted(tmp_path: Path) -> None:
    """Test that add_claude_trust_for_path is a no-op when path is already trusted."""
    config_file = find_user_config_in_isolated_mode()
    backup_file = find_user_config_in_isolated_mode().with_suffix(".json.bak")
    source_path = tmp_path / "source"
    source_path.mkdir()

    # Create config with already-trusted source
    config = {
        "projects": {
            str(source_path): {"allowedTools": ["bash"], "hasTrustDialogAccepted": True},
        }
    }
    config_file.write_text(json.dumps(config, indent=2))

    add_claude_trust_for_path(config_file, source_path)

    # No backup should be created (no modification)
    assert not backup_file.exists()
    # Config should be unchanged
    updated = json.loads(config_file.read_text())
    assert updated["projects"][str(source_path)]["allowedTools"] == ["bash"]


def test_add_claude_trust_updates_entry_when_trust_is_false(tmp_path: Path) -> None:
    """Test that add_claude_trust_for_path updates entry when hasTrustDialogAccepted is False."""
    config_file = find_user_config_in_isolated_mode()
    source_path = tmp_path / "source"
    source_path.mkdir()

    # Create config with untrusted entry that has other fields
    config = {
        "projects": {
            str(source_path): {"allowedTools": ["bash"], "hasTrustDialogAccepted": False},
        }
    }
    config_file.write_text(json.dumps(config, indent=2))

    add_claude_trust_for_path(config_file, source_path)

    updated = json.loads(config_file.read_text())
    entry = updated["projects"][str(source_path)]
    # Trust should be set
    assert entry["hasTrustDialogAccepted"] is True
    # Other fields preserved
    assert entry["allowedTools"] == ["bash"]


def test_add_claude_trust_handles_empty_config_file(tmp_path: Path) -> None:
    """Test that add_claude_trust_for_path handles empty config file."""
    config_file = find_user_config_in_isolated_mode()
    source_path = tmp_path / "source"
    source_path.mkdir()

    config_file.write_text("")

    add_claude_trust_for_path(config_file, source_path)

    config = json.loads(config_file.read_text())
    assert config["projects"][str(source_path)]["hasTrustDialogAccepted"] is True


# Tests for remove_claude_trust_for_path


def test_remove_claude_trust_removes_mngr_created_entry(tmp_path: Path) -> None:
    """Test that remove_claude_trust_for_path removes mngr-created entries."""
    config_file = find_user_config_in_isolated_mode()
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    config = {
        "projects": {
            str(worktree_path): {
                "allowedTools": [],
                "hasTrustDialogAccepted": True,
                "_mngrCreated": True,
                "_mngrSourcePath": "/some/source",
            },
            "/other/project": {"allowedTools": [], "hasTrustDialogAccepted": True},
        }
    }
    config_file.write_text(json.dumps(config, indent=2))

    result = remove_claude_trust_for_path(config_file, worktree_path)

    assert result is True
    updated_config = json.loads(config_file.read_text())
    assert str(worktree_path) not in updated_config["projects"]
    # Other entries should remain
    assert "/other/project" in updated_config["projects"]


def test_remove_claude_trust_skips_non_mngr_entry(tmp_path: Path) -> None:
    """Test that remove_claude_trust_for_path skips entries not created by mngr."""
    config_file = find_user_config_in_isolated_mode()
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    config = {
        "projects": {
            str(worktree_path): {"allowedTools": [], "hasTrustDialogAccepted": True},
        }
    }
    config_file.write_text(json.dumps(config, indent=2))

    result = remove_claude_trust_for_path(config_file, worktree_path)

    # Should return False since it's not an mngr-created entry
    assert result is False
    # Entry should still exist
    updated_config = json.loads(config_file.read_text())
    assert str(worktree_path) in updated_config["projects"]


def test_remove_claude_trust_returns_false_when_not_found(tmp_path: Path) -> None:
    """Test that remove_claude_trust_for_path returns False when entry doesn't exist."""
    config_file = find_user_config_in_isolated_mode()
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    config = {
        "projects": {
            "/other/project": {"allowedTools": [], "hasTrustDialogAccepted": True},
        }
    }
    config_file.write_text(json.dumps(config, indent=2))

    result = remove_claude_trust_for_path(config_file, worktree_path)

    assert result is False


def test_remove_claude_trust_returns_false_when_no_config(tmp_path: Path) -> None:
    """Test that remove_claude_trust_for_path returns False when config doesn't exist."""
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    # Config file doesn't exist (HOME points to tmp_path via autouse fixture)

    result = remove_claude_trust_for_path(find_user_config_in_isolated_mode(), worktree_path)

    assert result is False


def test_remove_claude_trust_returns_false_on_invalid_json(tmp_path: Path) -> None:
    """Test that remove_claude_trust_for_path returns False on invalid JSON.

    The JSON-decode path is the only error the production code catches.
    """
    config_file = find_user_config_in_isolated_mode()
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    config_file.write_text("{ invalid json }")

    # Should not raise, but return False
    result = remove_claude_trust_for_path(config_file, worktree_path)

    assert result is False


def test_remove_claude_trust_returns_false_when_empty_config(tmp_path: Path) -> None:
    """Test that remove_claude_trust_for_path returns False when config file is empty."""
    config_file = find_user_config_in_isolated_mode()
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    config_file.write_text("")

    result = remove_claude_trust_for_path(config_file, worktree_path)

    assert result is False


# Tests for check_effort_callout_dismissed / dismiss_effort_callout


def test_check_effort_callout_dismissed_succeeds_when_dismissed() -> None:
    """Test that check_effort_callout_dismissed passes when effortCalloutDismissed is true."""
    config_file = find_user_config_in_isolated_mode()
    config = {"effortCalloutDismissed": True}
    config_file.write_text(json.dumps(config, indent=2))

    # Should not raise
    check_effort_callout_dismissed(config_file)


def test_check_effort_callout_dismissed_raises_when_not_dismissed() -> None:
    """Test that check_effort_callout_dismissed raises when effortCalloutDismissed is false."""
    config_file = find_user_config_in_isolated_mode()
    config = {"effortCalloutDismissed": False}
    config_file.write_text(json.dumps(config, indent=2))

    with pytest.raises(ClaudeEffortCalloutNotDismissedError):
        check_effort_callout_dismissed(config_file)


def test_check_effort_callout_dismissed_raises_when_field_missing() -> None:
    """Test that check_effort_callout_dismissed raises when effortCalloutDismissed is absent."""
    config_file = find_user_config_in_isolated_mode()
    config = {"projects": {}}
    config_file.write_text(json.dumps(config, indent=2))

    with pytest.raises(ClaudeEffortCalloutNotDismissedError):
        check_effort_callout_dismissed(config_file)


def test_check_effort_callout_dismissed_raises_when_no_config() -> None:
    """Test that check_effort_callout_dismissed raises when config file doesn't exist."""
    with pytest.raises(ClaudeEffortCalloutNotDismissedError):
        check_effort_callout_dismissed(find_user_config_in_isolated_mode())


def test_check_effort_callout_dismissed_raises_when_empty_config() -> None:
    """Test that check_effort_callout_dismissed raises when config file is empty."""
    config_file = find_user_config_in_isolated_mode()
    config_file.write_text("")

    with pytest.raises(ClaudeEffortCalloutNotDismissedError):
        check_effort_callout_dismissed(config_file)


def test_dismiss_effort_callout_sets_field() -> None:
    """Test that dismiss_effort_callout sets effortCalloutDismissed to true."""
    config_file = find_user_config_in_isolated_mode()
    config = {"projects": {}}
    config_file.write_text(json.dumps(config, indent=2))

    dismiss_effort_callout(config_file)

    updated = json.loads(config_file.read_text())
    assert updated["effortCalloutDismissed"] is True
    assert "projects" in updated


def test_dismiss_effort_callout_is_noop_when_already_set() -> None:
    """Test that dismiss_effort_callout is a no-op when already dismissed."""
    config_file = find_user_config_in_isolated_mode()
    backup_file = find_user_config_in_isolated_mode().with_suffix(".json.bak")
    config = {"effortCalloutDismissed": True, "projects": {}}
    config_file.write_text(json.dumps(config, indent=2))
    content_before = config_file.read_text()

    dismiss_effort_callout(config_file)

    # The config file content must be byte-for-byte unchanged across the no-op call.
    assert config_file.read_text() == content_before
    # Secondary check: a no-op write would have created a .bak backup; it must not exist.
    assert not backup_file.exists()


def test_dismiss_effort_callout_creates_config_when_none_exists() -> None:
    """Test that dismiss_effort_callout creates config file if it doesn't exist."""
    config_file = find_user_config_in_isolated_mode()
    assert not config_file.exists()

    dismiss_effort_callout(config_file)

    assert config_file.exists()
    config = json.loads(config_file.read_text())
    assert config["effortCalloutDismissed"] is True


def test_dismiss_effort_callout_handles_empty_config() -> None:
    """Test that dismiss_effort_callout handles empty config file."""
    config_file = find_user_config_in_isolated_mode()
    config_file.write_text("")

    dismiss_effort_callout(config_file)

    config = json.loads(config_file.read_text())
    assert config["effortCalloutDismissed"] is True


# Tests for acknowledge_cost_threshold


def test_acknowledge_cost_threshold_sets_field() -> None:
    """Test that acknowledge_cost_threshold sets hasAcknowledgedCostThreshold to true."""
    config_file = find_user_config_in_isolated_mode()
    config = {"projects": {}}
    config_file.write_text(json.dumps(config, indent=2))

    acknowledge_cost_threshold(config_file)

    updated = json.loads(config_file.read_text())
    assert updated["hasAcknowledgedCostThreshold"] is True
    assert "projects" in updated


def test_acknowledge_cost_threshold_is_noop_when_already_set() -> None:
    """Test that acknowledge_cost_threshold is a no-op when already acknowledged."""
    config_file = find_user_config_in_isolated_mode()
    backup_file = find_user_config_in_isolated_mode().with_suffix(".json.bak")
    config = {"hasAcknowledgedCostThreshold": True, "projects": {}}
    config_file.write_text(json.dumps(config, indent=2))
    content_before = config_file.read_text()

    acknowledge_cost_threshold(config_file)

    # The config file content must be byte-for-byte unchanged across the no-op call.
    assert config_file.read_text() == content_before
    # Secondary check: a no-op write would have created a .bak backup; it must not exist.
    assert not backup_file.exists()


def test_acknowledge_cost_threshold_creates_config_when_none_exists() -> None:
    """Test that acknowledge_cost_threshold creates config file if it doesn't exist."""
    config_file = find_user_config_in_isolated_mode()
    assert not config_file.exists()

    acknowledge_cost_threshold(config_file)

    assert config_file.exists()
    config = json.loads(config_file.read_text())
    assert config["hasAcknowledgedCostThreshold"] is True


def test_acknowledge_cost_threshold_handles_empty_config() -> None:
    """Test that acknowledge_cost_threshold handles empty config file."""
    config_file = find_user_config_in_isolated_mode()
    config_file.write_text("")

    acknowledge_cost_threshold(config_file)

    config = json.loads(config_file.read_text())
    assert config["hasAcknowledgedCostThreshold"] is True


# Tests for disable_lsp_recommendations


def test_disable_lsp_recommendations_sets_field() -> None:
    config_file = find_user_config_in_isolated_mode()
    config_file.write_text(json.dumps({"projects": {}}, indent=2))

    disable_lsp_recommendations(config_file)

    updated = json.loads(config_file.read_text())
    assert updated["lspRecommendationDisabled"] is True
    assert updated["projects"] == {}


def test_disable_lsp_recommendations_is_noop_when_already_set() -> None:
    config_file = find_user_config_in_isolated_mode()
    backup_file = config_file.with_suffix(".json.bak")
    config = {"lspRecommendationDisabled": True, "projects": {}}
    config_file.write_text(json.dumps(config, indent=2))
    content_before = config_file.read_text()

    disable_lsp_recommendations(config_file)

    assert config_file.read_text() == content_before
    assert not backup_file.exists()


def test_disable_lsp_recommendations_creates_config_when_none_exists() -> None:
    config_file = find_user_config_in_isolated_mode()
    assert not config_file.exists()

    disable_lsp_recommendations(config_file)

    assert json.loads(config_file.read_text())["lspRecommendationDisabled"] is True


# Tests for check_claude_dialogs_dismissed / auto_dismiss_claude_dialogs


def test_check_claude_dialogs_dismissed_checks_trust(tmp_path: Path) -> None:
    """Test that check_claude_dialogs_dismissed checks trust for source_path."""
    config_file = find_user_config_in_isolated_mode()
    source_path = tmp_path / "source"
    source_path.mkdir()

    # Config has effort dismissed but source is NOT trusted
    config = {"effortCalloutDismissed": True, "projects": {}}
    config_file.write_text(json.dumps(config, indent=2))

    with pytest.raises(ClaudeDirectoryNotTrustedError):
        check_claude_dialogs_dismissed(config_file, source_path)


def test_check_claude_dialogs_dismissed_checks_effort_callout(tmp_path: Path) -> None:
    """Test that check_claude_dialogs_dismissed checks effort callout."""
    config_file = find_user_config_in_isolated_mode()
    source_path = tmp_path / "source"
    source_path.mkdir()

    # Trust and onboarding are both set, so the effort callout is the ONLY
    # remaining undismissed dialog. This isolates the effort check: the raised
    # error type is genuinely attributable to the effort callout rather than
    # being correct only by the trust -> effort -> onboarding check ordering.
    config = {
        "hasCompletedOnboarding": True,
        "projects": {
            str(source_path): {"hasTrustDialogAccepted": True},
        },
    }
    config_file.write_text(json.dumps(config, indent=2))

    with pytest.raises(ClaudeEffortCalloutNotDismissedError):
        check_claude_dialogs_dismissed(config_file, source_path)


def test_check_claude_dialogs_dismissed_passes_when_all_set(tmp_path: Path) -> None:
    """Test that check_claude_dialogs_dismissed passes when all dialogs are set."""
    config_file = find_user_config_in_isolated_mode()
    source_path = tmp_path / "source"
    source_path.mkdir()

    config = {
        "effortCalloutDismissed": True,
        "hasCompletedOnboarding": True,
        "bypassPermissionsModeAccepted": True,
        "projects": {
            str(source_path): {"hasTrustDialogAccepted": True},
        },
    }
    config_file.write_text(json.dumps(config, indent=2))

    check_claude_dialogs_dismissed(config_file, source_path)


def test_auto_dismiss_claude_dialogs_sets_all(tmp_path: Path) -> None:
    """Test that auto_dismiss_claude_dialogs sets all dialog fields."""
    config_file = find_user_config_in_isolated_mode()
    source_path = tmp_path / "source"
    source_path.mkdir()

    config = {"projects": {}}
    config_file.write_text(json.dumps(config, indent=2))

    auto_dismiss_claude_dialogs(config_file, source_path)

    updated = json.loads(config_file.read_text())
    assert updated["effortCalloutDismissed"] is True
    assert updated["hasCompletedOnboarding"] is True
    assert updated["hasAcknowledgedCostThreshold"] is True
    assert updated["lspRecommendationDisabled"] is True
    assert updated["projects"][str(source_path)]["hasTrustDialogAccepted"] is True
    # bypassPermissionsModeAccepted is NOT set (Claude Code resets it;
    # skipDangerousModePermissionPrompt in settings.json handles this instead)


def test_functions_work_with_non_global_config_path(tmp_path: Path) -> None:
    """Test that trust functions work with a non-global config path (per-agent config)."""
    config_path = tmp_path / "agent_config" / ".claude.json"
    config_path.parent.mkdir(parents=True)
    source_path = tmp_path / "work"
    source_path.mkdir()

    # Should create the file at the custom path
    add_claude_trust_for_path(config_path, source_path)

    assert config_path.exists()
    config = json.loads(config_path.read_text())
    assert config["projects"][str(source_path)]["hasTrustDialogAccepted"] is True

    # Should read from the custom path
    assert is_source_directory_trusted(config_path, source_path) is True

    # Dismiss effort callout at custom path
    dismiss_effort_callout(config_path)
    updated = json.loads(config_path.read_text())
    assert updated["effortCalloutDismissed"] is True

    # Global config should be untouched
    global_config = find_user_config_in_isolated_mode()
    assert not global_config.exists()


# Tests for get_claude_config_dir
# Note: the autouse setup_test_mngr_env fixture clears CLAUDE_CONFIG_DIR
# and ORIGINAL_CLAUDE_CONFIG_DIR via isolate_home, so tests start clean.


def test_get_claude_config_dir_defaults_to_home_dot_claude() -> None:
    """Without CLAUDE_CONFIG_DIR, returns ~/.claude (autouse fixture already clears env)."""
    result = get_claude_config_dir()
    assert result == Path.home() / ".claude"


def test_get_claude_config_dir_respects_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With CLAUDE_CONFIG_DIR set, returns that path."""
    custom_dir = tmp_path / "custom-claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom_dir))
    result = get_claude_config_dir()
    assert result == custom_dir


def test_get_claude_config_dir_ignores_empty_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty CLAUDE_CONFIG_DIR is treated as unset."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    result = get_claude_config_dir()
    assert result == Path.home() / ".claude"


# Tests for get_user_claude_config_dir


def test_get_user_claude_config_dir_defaults_to_config_dir() -> None:
    """Without ORIGINAL_CLAUDE_CONFIG_DIR, falls back to get_claude_config_dir()."""
    result = get_user_claude_config_dir()
    assert result == Path.home() / ".claude"


def test_get_user_claude_config_dir_respects_original_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With ORIGINAL_CLAUDE_CONFIG_DIR set and existing on disk, returns that path even if CLAUDE_CONFIG_DIR differs."""
    user_dir = tmp_path / "user-claude"
    user_dir.mkdir()
    agent_dir = tmp_path / "agent-claude"
    agent_dir.mkdir()
    monkeypatch.setenv("ORIGINAL_CLAUDE_CONFIG_DIR", str(user_dir))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(agent_dir))
    result = get_user_claude_config_dir()
    assert result == user_dir


def test_get_user_claude_config_dir_falls_back_to_claude_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without ORIGINAL_CLAUDE_CONFIG_DIR, uses CLAUDE_CONFIG_DIR."""
    custom_dir = tmp_path / "custom-claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom_dir))
    result = get_user_claude_config_dir()
    assert result == custom_dir


def test_get_user_claude_config_dir_falls_back_when_original_does_not_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If ORIGINAL_CLAUDE_CONFIG_DIR points at a non-existent directory, fall back to CLAUDE_CONFIG_DIR.

    This is the nested-sandbox case: ORIGINAL_CLAUDE_CONFIG_DIR was inherited
    from the host (e.g. /Users/<user>/.claude on macOS) but we are now running
    inside a Linux VM where that path does not exist. The per-agent
    CLAUDE_CONFIG_DIR is where the live config (and credentials) actually
    live, so we treat ORIGINAL as if it were unset.
    """
    bogus_user_dir = tmp_path / "does-not-exist-on-disk"
    agent_dir = tmp_path / "agent-claude"
    agent_dir.mkdir()
    monkeypatch.setenv("ORIGINAL_CLAUDE_CONFIG_DIR", str(bogus_user_dir))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(agent_dir))

    result = get_user_claude_config_dir()

    assert result == agent_dir


def test_get_user_claude_config_dir_falls_back_when_original_is_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If ORIGINAL_CLAUDE_CONFIG_DIR points at a non-directory, fall back to CLAUDE_CONFIG_DIR."""
    not_a_dir = tmp_path / "regular-file"
    not_a_dir.write_text("not a directory")
    agent_dir = tmp_path / "agent-claude"
    agent_dir.mkdir()
    monkeypatch.setenv("ORIGINAL_CLAUDE_CONFIG_DIR", str(not_a_dir))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(agent_dir))

    result = get_user_claude_config_dir()

    assert result == agent_dir


def test_get_user_claude_config_dir_credentials_fallback_resolves_to_per_agent_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: nested-sandbox scenario resolves .credentials.json from the per-agent dir.

    Reproduces the bug fixed by this change: ORIGINAL_CLAUDE_CONFIG_DIR points
    at a host path that doesn't exist inside the VM, the per-agent
    CLAUDE_CONFIG_DIR holds the live .credentials.json, and callers that
    resolve credentials via get_user_claude_config_dir() / ".credentials.json"
    must end up pointing at the per-agent file.
    """
    bogus_host_dir = tmp_path / "Users" / "someone" / ".claude"
    agent_dir = tmp_path / "agent-claude"
    agent_dir.mkdir()
    (agent_dir / ".credentials.json").write_text('{"token": "abc"}')
    monkeypatch.setenv("ORIGINAL_CLAUDE_CONFIG_DIR", str(bogus_host_dir))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(agent_dir))

    resolved = get_user_claude_config_dir() / ".credentials.json"

    assert resolved.exists()
    assert resolved.read_text() == '{"token": "abc"}'


# Tests for resolve_shared_claude_config_dir


def test_resolve_shared_claude_config_dir_returns_env_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With CLAUDE_CONFIG_DIR set to a non-empty path, returns it as a Path."""
    target = tmp_path / "shared-claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(target))
    assert resolve_shared_claude_config_dir() == target


def test_resolve_shared_claude_config_dir_falls_back_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without CLAUDE_CONFIG_DIR, falls back to ``~/.claude/`` (claude's own default)."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert resolve_shared_claude_config_dir() == Path.home() / ".claude"


def test_resolve_shared_claude_config_dir_falls_back_when_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty CLAUDE_CONFIG_DIR is treated the same as unset and falls back to ``~/.claude/``."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    assert resolve_shared_claude_config_dir() == Path.home() / ".claude"


# Tests for find_user_config_in_unisolated_mode


def test_find_user_config_in_unisolated_mode_uses_env_dir_when_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With CLAUDE_CONFIG_DIR set, the shared config file lives inside that dir."""
    target = tmp_path / "shared-claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(target))
    assert find_user_config_in_unisolated_mode() == target / ".claude.json"


def test_find_user_config_in_unisolated_mode_falls_back_to_home_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without CLAUDE_CONFIG_DIR, the shared config file is claude's default ~/.claude.json."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert find_user_config_in_unisolated_mode() == Path.home() / ".claude.json"


# Tests for find_user_config_in_isolated_mode


def test_find_user_config_in_isolated_mode_defaults_to_home() -> None:
    """Without env vars and no file on disk, returns ~/.claude.json."""
    result = find_user_config_in_isolated_mode()
    assert result == Path.home() / ".claude.json"


def test_find_user_config_in_isolated_mode_returns_default_path() -> None:
    """Without env vars, returns ~/.claude.json when it exists."""
    config = Path.home() / ".claude.json"
    config.write_text(json.dumps({}, indent=2))

    result = find_user_config_in_isolated_mode()
    assert result == config


def test_find_user_config_in_isolated_mode_defaults_to_inside_dir_with_original_dir_but_no_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With ORIGINAL_CLAUDE_CONFIG_DIR set but no config files, returns the inside-dir path."""
    user_dir = tmp_path / "user-claude"
    user_dir.mkdir()
    monkeypatch.setenv("ORIGINAL_CLAUDE_CONFIG_DIR", str(user_dir))

    result = find_user_config_in_isolated_mode()
    assert result == user_dir / ".claude.json"


def test_find_user_config_in_isolated_mode_finds_inside_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With ORIGINAL_CLAUDE_CONFIG_DIR set, finds .claude.json inside it."""
    user_dir = tmp_path / "user-claude"
    user_dir.mkdir()
    monkeypatch.setenv("ORIGINAL_CLAUDE_CONFIG_DIR", str(user_dir))

    inside = user_dir / ".claude.json"
    inside.write_text(json.dumps({}, indent=2))

    result = find_user_config_in_isolated_mode()
    assert result == inside


def test_find_user_config_in_isolated_mode_finds_beside_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finds ~/.claude.json (beside ~/.claude/) when only beside-dir config exists.

    The default Claude Code layout stores .claude.json beside the config dir
    (~/.claude.json), not inside it (~/.claude/.claude.json). When an agent's
    ORIGINAL_CLAUDE_CONFIG_DIR points to ~/.claude, the function should find
    the config file at the beside-dir location.
    """
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ORIGINAL_CLAUDE_CONFIG_DIR", str(claude_dir))

    beside_config = Path.home() / ".claude.json"
    beside_config.write_text(json.dumps({"projects": {}}, indent=2))

    result = find_user_config_in_isolated_mode()
    assert result == beside_config


def test_find_user_config_in_isolated_mode_prefers_inside_dir_when_both_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When both inside-dir and beside-dir configs exist, prefers inside-dir."""
    claude_dir = Path.home() / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ORIGINAL_CLAUDE_CONFIG_DIR", str(claude_dir))

    inside_config = claude_dir / ".claude.json"
    inside_config.write_text(json.dumps({"inside": True}, indent=2))
    beside_config = Path.home() / ".claude.json"
    beside_config.write_text(json.dumps({"beside": True}, indent=2))

    result = find_user_config_in_isolated_mode()
    assert result == inside_config


def test_find_user_config_in_isolated_mode_ignores_claude_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without ORIGINAL_CLAUDE_CONFIG_DIR, ignores CLAUDE_CONFIG_DIR (per-agent dir)."""
    custom_dir = tmp_path / "custom-claude"
    custom_dir.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom_dir))

    # File exists in per-agent dir but not at ~/.claude.json
    config = custom_dir / ".claude.json"
    config.write_text(json.dumps({}, indent=2))

    # Should return the default user path, not the per-agent path
    result = find_user_config_in_isolated_mode()
    assert result == Path.home() / ".claude.json"


@pytest.mark.parametrize(
    "raw, expected",
    [
        # Slashes and leading slash become '-' (the original behavior, preserved).
        ("/Users/foo/bar", "-Users-foo-bar"),
        # Dots become '-' (the original behavior, preserved).
        ("/a.b.c", "-a-b-c"),
        # Underscores become '-' (newly added by this branch).
        ("/foo_bar/baz_qux", "-foo-bar-baz-qux"),
        # Spaces and tabs become '-' (newly added).
        ("/with space/and\ttab", "-with-space-and-tab"),
        # '@' and '+' become '-' (newly added).
        ("/user@host/foo+bar", "-user-host-foo-bar"),
        # Non-ASCII letters become '-' (newly added). Each non-ASCII char is one
        # codepoint in str(path), so each maps to exactly one '-'. The leading
        # slash and the slash between segments each contribute one '-' as well.
        ("/café/naïve", "-caf--na-ve"),
        ("/中文/path", "----path"),
        # Hyphens and ASCII alphanumerics are preserved.
        ("/already-dashed/Mixed123", "-already-dashed-Mixed123"),
        # Consecutive special chars are NOT collapsed (we mirror Claude Code's
        # 1:1 mapping; collapsing would create dir-name collisions).
        ("/a..b", "-a--b"),
        ("/a__b", "-a--b"),
    ],
)
def test_encode_claude_project_dir_name(raw: str, expected: str) -> None:
    """encode_claude_project_dir_name maps every non-[A-Za-z0-9-] char to '-'.

    Pins the behavior introduced when the encoder was broadened to match
    Claude Code's actual algorithm (anthropics/claude-code#19972). If this
    encoder ever regresses to ``replace("/", "-").replace(".", "-")`` or to a
    pattern that treats ``_`` as a word char (e.g. ``\\W``), several of these
    cases will fail -- which is the point: a divergence here silently breaks
    ``mngr create --adopt``.
    """
    assert encode_claude_project_dir_name(Path(raw)) == expected


def _chat_meta_q(keybindings: dict[str, Any]) -> str | None:
    """Return the action bound to meta+q in the Chat context of a keybindings dict, or None."""
    for entry in keybindings.get("bindings", []):
        if entry.get("context") == "Chat":
            return entry.get("bindings", {}).get("meta+q")
    return None


def test_ensure_tap_keybinding_merges_into_existing_chat_entry(tmp_path: Path) -> None:
    """Adds meta+q -> chat:cancel to an existing Chat entry without disturbing its other bindings."""
    path = tmp_path / "keybindings.json"
    path.write_text(
        json.dumps(
            {
                "$schema": "https://example/schema.json",
                "bindings": [
                    {"context": "Global", "bindings": {"ctrl+t": "app:toggleTodos"}},
                    {"context": "Chat", "bindings": {"escape": "chat:cancel", "enter": "chat:submit"}},
                ],
            }
        )
    )
    ensure_chat_cancel_tap_keybinding(path)
    result = json.loads(path.read_text())
    assert _chat_meta_q(result) == "chat:cancel"
    # Existing metadata and bindings survive untouched.
    assert result["$schema"] == "https://example/schema.json"
    chat = next(e for e in result["bindings"] if e["context"] == "Chat")
    assert chat["bindings"]["escape"] == "chat:cancel"
    assert chat["bindings"]["enter"] == "chat:submit"


def test_ensure_tap_keybinding_creates_file_and_entry_when_absent(tmp_path: Path) -> None:
    """Creates the file, bindings list, and Chat entry when none exist."""
    path = tmp_path / "keybindings.json"
    assert not path.exists()
    ensure_chat_cancel_tap_keybinding(path)
    result = json.loads(path.read_text())
    assert _chat_meta_q(result) == "chat:cancel"


def test_ensure_tap_keybinding_creates_chat_entry_when_only_other_contexts_present(tmp_path: Path) -> None:
    """Appends a fresh Chat entry when the file has contexts but no Chat one."""
    path = tmp_path / "keybindings.json"
    path.write_text(json.dumps({"bindings": [{"context": "Global", "bindings": {"ctrl+t": "app:toggleTodos"}}]}))
    ensure_chat_cancel_tap_keybinding(path)
    result = json.loads(path.read_text())
    assert _chat_meta_q(result) == "chat:cancel"
    assert any(e["context"] == "Global" for e in result["bindings"])


def test_ensure_tap_keybinding_never_clobbers_existing_chat_meta_q(tmp_path: Path) -> None:
    """A meta+q already bound in Chat (to anything) is left untouched."""
    path = tmp_path / "keybindings.json"
    path.write_text(json.dumps({"bindings": [{"context": "Chat", "bindings": {"meta+q": "chat:modelPicker"}}]}))
    ensure_chat_cancel_tap_keybinding(path)
    assert _chat_meta_q(json.loads(path.read_text())) == "chat:modelPicker"


def test_ensure_tap_keybinding_never_clobbers_global_meta_q(tmp_path: Path) -> None:
    """A meta+q bound in Global blocks the Chat binding (the chord would be shadowed)."""
    path = tmp_path / "keybindings.json"
    path.write_text(
        json.dumps(
            {
                "bindings": [
                    {"context": "Global", "bindings": {"meta+q": "app:quit"}},
                    {"context": "Chat", "bindings": {"escape": "chat:cancel"}},
                ]
            }
        )
    )
    ensure_chat_cancel_tap_keybinding(path)
    # Neither the Global binding nor the Chat entry gains a meta+q.
    result = json.loads(path.read_text())
    assert _chat_meta_q(result) is None
    global_entry = next(e for e in result["bindings"] if e["context"] == "Global")
    assert global_entry["bindings"]["meta+q"] == "app:quit"


def test_ensure_tap_keybinding_unrelated_context_meta_q_does_not_block(tmp_path: Path) -> None:
    """A meta+q bound only in an unrelated context (not Chat/Global) does not block the merge."""
    path = tmp_path / "keybindings.json"
    path.write_text(json.dumps({"bindings": [{"context": "Settings", "bindings": {"meta+q": "settings:something"}}]}))
    ensure_chat_cancel_tap_keybinding(path)
    assert _chat_meta_q(json.loads(path.read_text())) == "chat:cancel"


def test_ensure_tap_keybinding_is_idempotent(tmp_path: Path) -> None:
    """Running twice leaves exactly one meta+q -> chat:cancel and identical content."""
    path = tmp_path / "keybindings.json"
    ensure_chat_cancel_tap_keybinding(path)
    first = path.read_text()
    ensure_chat_cancel_tap_keybinding(path)
    assert path.read_text() == first
    assert _chat_meta_q(json.loads(first)) == "chat:cancel"


def test_ensure_tap_keybinding_leaves_corrupt_file_untouched(tmp_path: Path) -> None:
    """A file that is not valid JSON is left exactly as-is rather than overwritten."""
    path = tmp_path / "keybindings.json"
    path.write_text("{ this is not valid json")
    ensure_chat_cancel_tap_keybinding(path)
    assert path.read_text() == "{ this is not valid json"


def test_ensure_tap_keybinding_replaces_non_dict_chat_bindings(tmp_path: Path) -> None:
    """A Chat entry whose "bindings" is not an object is replaced with a fresh dict, not crashed on."""
    path = tmp_path / "keybindings.json"
    path.write_text(json.dumps({"bindings": [{"context": "Chat", "bindings": "not-a-dict"}]}))
    ensure_chat_cancel_tap_keybinding(path)
    result = json.loads(path.read_text())
    assert _chat_meta_q(result) == "chat:cancel"


def _write_binding_and_marker(
    tmp_path: Path, chat_meta_q: str | None, keybindings_before_marker: bool
) -> tuple[Path, Path]:
    """Write a keybindings.json (Chat meta+q optionally set) and a process marker with ordered mtimes."""
    keybindings_path = tmp_path / "keybindings.json"
    chat_bindings: dict[str, str] = {"escape": "chat:cancel"}
    if chat_meta_q is not None:
        chat_bindings["meta+q"] = chat_meta_q
    keybindings_path.write_text(json.dumps({"bindings": [{"context": "Chat", "bindings": chat_bindings}]}))
    marker_path = tmp_path / "claude_process_started"
    marker_path.write_text("")
    # Order the two files' mtimes explicitly so the test does not depend on write timing.
    if keybindings_before_marker:
        os.utime(keybindings_path, (1000, 1000))
        os.utime(marker_path, (2000, 2000))
    else:
        os.utime(keybindings_path, (2000, 2000))
        os.utime(marker_path, (1000, 1000))
    return keybindings_path, marker_path


def test_is_tap_binding_active_true_when_bound_and_predates_marker(tmp_path: Path) -> None:
    """Active when Chat binds meta+q -> chat:cancel and the file predates the process marker."""
    keybindings_path, marker_path = _write_binding_and_marker(tmp_path, "chat:cancel", keybindings_before_marker=True)
    assert is_tap_binding_active(keybindings_path, marker_path) is True


def test_is_tap_binding_active_false_when_edited_after_launch(tmp_path: Path) -> None:
    """Inactive (conservative) when the binding is present but written after the process started."""
    keybindings_path, marker_path = _write_binding_and_marker(tmp_path, "chat:cancel", keybindings_before_marker=False)
    assert is_tap_binding_active(keybindings_path, marker_path) is False


def test_is_tap_binding_active_false_when_meta_q_bound_elsewhere(tmp_path: Path) -> None:
    """Inactive when Chat binds meta+q to something other than chat:cancel."""
    keybindings_path, marker_path = _write_binding_and_marker(
        tmp_path, "chat:modelPicker", keybindings_before_marker=True
    )
    assert is_tap_binding_active(keybindings_path, marker_path) is False


def test_is_tap_binding_active_false_when_chord_absent(tmp_path: Path) -> None:
    """Inactive when the Chat context has no meta+q binding at all."""
    keybindings_path, marker_path = _write_binding_and_marker(tmp_path, None, keybindings_before_marker=True)
    assert is_tap_binding_active(keybindings_path, marker_path) is False


def test_is_tap_binding_active_false_when_marker_missing(tmp_path: Path) -> None:
    """Inactive when the process-started marker is absent (no live process to tap)."""
    keybindings_path, _ = _write_binding_and_marker(tmp_path, "chat:cancel", keybindings_before_marker=True)
    assert is_tap_binding_active(keybindings_path, tmp_path / "does_not_exist") is False


def test_is_tap_binding_active_false_when_keybindings_missing(tmp_path: Path) -> None:
    """Inactive when keybindings.json does not exist."""
    marker_path = tmp_path / "claude_process_started"
    marker_path.write_text("")
    assert is_tap_binding_active(tmp_path / "missing.json", marker_path) is False


def test_is_tap_binding_active_false_when_keybindings_malformed(tmp_path: Path) -> None:
    """A corrupt keybindings.json reads as not-active, never raises. ``ensure_chat_cancel_tap_keybinding``
    tolerates (and does not repair) a malformed file, so the gate must not raise on it -- the stop
    button then falls back to the base restart-drain instead of 500ing."""
    keybindings_path = tmp_path / "keybindings.json"
    keybindings_path.write_text("{ this is not valid json")
    marker_path = tmp_path / "claude_process_started"
    marker_path.write_text("")
    assert is_tap_binding_active(keybindings_path, marker_path) is False


def test_build_permission_auto_allow_hooks_config_has_permission_request_hook() -> None:
    """build_permission_auto_allow_hooks_config should produce a PermissionRequest hook with wildcard matcher."""
    config = build_permission_auto_allow_hooks_config()
    assert "hooks" in config
    assert "PermissionRequest" in config["hooks"]
    permission_hooks = config["hooks"]["PermissionRequest"]
    assert len(permission_hooks) == 1
    hook_entry = permission_hooks[0]
    assert hook_entry["matcher"] == "*"
    assert len(hook_entry["hooks"]) == 1
    inner_hook = hook_entry["hooks"][0]
    assert inner_hook["type"] == "command"
    assert inner_hook["timeout"] == 5
    assert "allow" in inner_hook["command"]
    assert "PermissionRequest" in inner_hook["command"]


def test_mark_claude_agent_idle_clears_markers_and_emits_activity_event(tmp_path: Path) -> None:
    """mark_claude_agent_idle removes both markers and appends one format-conformant activity event.

    It runs the same shell snippet the Notification / SessionStart / Stop hooks run, so the
    emitted line must match the hooks' activity-event format exactly."""
    state_dir = tmp_path / "agent"
    state_dir.mkdir()
    (state_dir / "active").write_text("")
    (state_dir / "permissions_waiting").write_text("")
    host_dir = tmp_path / "host"
    host_dir.mkdir()

    mark_claude_agent_idle(state_dir, host_dir)

    # Both markers are cleared, so the agent stops reporting RUNNING.
    assert not (state_dir / "active").exists()
    assert not (state_dir / "permissions_waiting").exists()
    # Exactly one activity event was appended, in the hooks' own format.
    events_file = host_dir / "events" / "mngr" / "activity" / "events.jsonl"
    lines = events_file.read_text().splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["source"] == "mngr/activity"
    assert event["type"] == "activity"
    assert event["event_id"].startswith("evt-")
    assert event["timestamp"].endswith("Z")


def test_mark_claude_agent_idle_is_idempotent_on_absent_markers(tmp_path: Path) -> None:
    """Absent markers are a no-op (``rm -f``); the activity event is still emitted."""
    state_dir = tmp_path / "agent"
    state_dir.mkdir()
    host_dir = tmp_path / "host"
    host_dir.mkdir()

    mark_claude_agent_idle(state_dir, host_dir)

    assert not (state_dir / "active").exists()
    events_file = host_dir / "events" / "mngr" / "activity" / "events.jsonl"
    assert len(events_file.read_text().splitlines()) == 1


_UTC_HOOK_TIMESTAMP_PATTERN = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.000000000Z"

_REQUIRES_JQ = pytest.mark.skipif(shutil.which("jq") is None, reason="jq is required to run the compaction hooks")


def _readiness_hook_command(event_name: str, hook_index: int = 0) -> str:
    hooks = build_readiness_hooks_config(is_permission_auto_allow_enabled=False)["hooks"]
    return hooks[event_name][0]["hooks"][hook_index]["command"]


def _run_hook_command(
    command: str,
    payload: str,
    state_dir: Path,
    host_dir: Path,
    shell: str = "bash",
    path: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a readiness hook command the way Claude Code does: payload on stdin, guard satisfied."""
    return subprocess.run(
        [shell, "-c", command],
        input=payload,
        env={
            "MAIN_CLAUDE_SESSION_ID": "sess-compaction-48213",
            "MNGR_AGENT_STATE_DIR": str(state_dir),
            "MNGR_HOST_DIR": str(host_dir),
            "PATH": os.environ.get("PATH", "") if path is None else path,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )


def _make_state_and_host_dirs(tmp_path: Path) -> tuple[Path, Path]:
    state_dir = tmp_path / "agent"
    state_dir.mkdir()
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    return state_dir, host_dir


def _assert_single_activity_event(host_dir: Path) -> None:
    events_file = host_dir / "events" / "mngr" / "activity" / "events.jsonl"
    lines = events_file.read_text().splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["source"] == "mngr/activity"
    assert event["type"] == "activity"
    assert event["event_id"].startswith("evt-")
    assert re.fullmatch(_UTC_HOOK_TIMESTAMP_PATTERN, event["timestamp"])


def test_build_readiness_hooks_config_has_compaction_hooks() -> None:
    """PreCompact and PostCompact are registered unmatched, guarded, and always exit 0."""
    config = build_readiness_hooks_config(is_permission_auto_allow_enabled=False)

    for event_name in ("PreCompact", "PostCompact"):
        groups = config["hooks"][event_name]
        assert len(groups) == 1
        assert "matcher" not in groups[0]
        assert len(groups[0]["hooks"]) == 1
        command = groups[0]["hooks"][0]["command"]
        assert command.startswith(MAIN_SESSION_ONLY_GUARD)
        assert command.endswith("; exit 0")

    assert _readiness_hook_command("PreCompact")[len(MAIN_SESSION_ONLY_GUARD) :] == snapshot(
        '_MNGR_HOOK_INPUT=$(cat); _MNGR_TRIGGER=$(printf \'%s\' "$_MNGR_HOOK_INPUT" | jq -r \'.trigger // "unknown"\' 2>/dev/null); case "$_MNGR_TRIGGER" in manual|auto) ;; *) _MNGR_TRIGGER=unknown ;; esac; printf \'{"trigger": "%s", "started_at": "%s"}\\n\' "$_MNGR_TRIGGER" "$(date -u +"%Y-%m-%dT%H:%M:%S.000000000Z")" > "$MNGR_AGENT_STATE_DIR/compacting.tmp" && mv "$MNGR_AGENT_STATE_DIR/compacting.tmp" "$MNGR_AGENT_STATE_DIR/compacting"; mkdir -p $MNGR_HOST_DIR/events/mngr/activity && echo \'{"source": "mngr/activity", "type": "activity", "event_id": "\'"evt-$(head -c 16 /dev/urandom | xxd -p)"\'", "timestamp": "\'"$(date -u +"%Y-%m-%dT%H:%M:%S.000000000Z")"\'"}\' >> $MNGR_HOST_DIR/events/mngr/activity/events.jsonl; exit 0'
    )
    assert _readiness_hook_command("PostCompact")[len(MAIN_SESSION_ONLY_GUARD) :] == snapshot(
        '_MNGR_HOOK_INPUT=$(cat); _MNGR_TRIGGER=$(printf \'%s\' "$_MNGR_HOOK_INPUT" | jq -r \'.trigger // "unknown"\' 2>/dev/null); case "$_MNGR_TRIGGER" in manual|auto) ;; *) _MNGR_TRIGGER=unknown ;; esac; printf \'{"trigger": "%s", "ended_at": "%s"}\\n\' "$_MNGR_TRIGGER" "$(date -u +"%Y-%m-%dT%H:%M:%S.000000000Z")" > "$MNGR_AGENT_STATE_DIR/last_compaction.json.tmp" && mv "$MNGR_AGENT_STATE_DIR/last_compaction.json.tmp" "$MNGR_AGENT_STATE_DIR/last_compaction.json"; rm -f "$MNGR_AGENT_STATE_DIR/compacting"; mkdir -p $MNGR_HOST_DIR/events/mngr/activity && echo \'{"source": "mngr/activity", "type": "activity", "event_id": "\'"evt-$(head -c 16 /dev/urandom | xxd -p)"\'", "timestamp": "\'"$(date -u +"%Y-%m-%dT%H:%M:%S.000000000Z")"\'"}\' >> $MNGR_HOST_DIR/events/mngr/activity/events.jsonl; exit 0'
    )


def test_build_readiness_hooks_config_session_start_startup_branch_removes_compacting_marker() -> None:
    """The startup|resume branch removes a stranded 'compacting' marker before resetting the activity markers."""
    command = _readiness_hook_command("SessionStart", hook_index=4)

    assert (
        'case "$_MNGR_SOURCE" in startup|resume) rm -f "$MNGR_AGENT_STATE_DIR/compacting";'
        ' rm -f "$MNGR_AGENT_STATE_DIR"/background_tasks/task-*;'
        ' touch "$MNGR_AGENT_STATE_DIR/claude_process_started" && rm -f "$MNGR_AGENT_STATE_DIR/active"'
    ) in command


def test_hook_background_task_name_prefix_matches_the_stop_hook_script() -> None:
    """The Stop hook script spells the prefix as its own literal, which must equal the Python constant."""
    script = (Path(__file__).parent / "resources" / "wait_for_stop_hook.sh").read_text()

    assert f'BACKGROUND_TASK_NAME_PREFIX="{HOOK_BACKGROUND_TASK_NAME_PREFIX}"' in script


def _write_background_task_records(state_dir: Path) -> Path:
    """Lay out one record the stop hook owns and one a different writer owns."""
    record_dir = state_dir / "background_tasks"
    record_dir.mkdir()
    (record_dir / f"{HOOK_BACKGROUND_TASK_NAME_PREFIX}b3tzesn7m").write_text(
        "seen:1767355200 kind:SHELL native_type:shell\n"
    )
    (record_dir / "mngr-long-build").write_text("pid:4821\n")
    return record_dir


@_REQUIRES_JQ
@pytest.mark.parametrize("source", ["startup", "resume"])
def test_session_start_clears_the_background_task_records_of_the_process_that_died(
    tmp_path: Path, source: str
) -> None:
    """A startup or resume removes the Stop hook's records and leaves another writer's."""
    state_dir, host_dir = _make_state_and_host_dirs(tmp_path)
    (state_dir / "active").write_text("")
    record_dir = _write_background_task_records(state_dir)
    payload = json.dumps({"session_id": "sess-compaction-48213", "source": source})

    result = _run_hook_command(_readiness_hook_command("SessionStart", hook_index=4), payload, state_dir, host_dir)

    assert result.returncode == 0, f"hook failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    assert not (state_dir / "active").exists()
    assert [path.name for path in record_dir.iterdir()] == ["mngr-long-build"]


@_REQUIRES_JQ
def test_session_start_leaves_the_background_task_records_alone_on_a_compaction(tmp_path: Path) -> None:
    """Auto-compaction fires mid-turn, so the work it interrupts is still in flight."""
    state_dir, host_dir = _make_state_and_host_dirs(tmp_path)
    record_dir = _write_background_task_records(state_dir)
    payload = json.dumps({"session_id": "sess-compaction-48213", "source": "compact"})

    result = _run_hook_command(_readiness_hook_command("SessionStart", hook_index=4), payload, state_dir, host_dir)

    assert result.returncode == 0, f"hook failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    assert sorted(path.name for path in record_dir.iterdir()) == [
        "mngr-long-build",
        f"{HOOK_BACKGROUND_TASK_NAME_PREFIX}b3tzesn7m",
    ]


@_REQUIRES_JQ
def test_session_start_resets_an_agent_that_never_recorded_any_work(tmp_path: Path) -> None:
    """The ordinary restart: no record directory at all, and the marker reset must still land."""
    state_dir, host_dir = _make_state_and_host_dirs(tmp_path)
    (state_dir / "active").write_text("")
    payload = json.dumps({"session_id": "sess-compaction-48213", "source": "startup"})

    result = _run_hook_command(_readiness_hook_command("SessionStart", hook_index=4), payload, state_dir, host_dir)

    assert result.returncode == 0, f"hook failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    assert not (state_dir / "active").exists()
    assert not (state_dir / "background_tasks").exists()


@_REQUIRES_JQ
@pytest.mark.parametrize("trigger", ["manual", "auto"])
def test_pre_compact_hook_writes_marker_with_trigger_and_emits_one_activity_event(
    tmp_path: Path, trigger: str
) -> None:
    state_dir, host_dir = _make_state_and_host_dirs(tmp_path)
    payload = json.dumps({"session_id": "sess-compaction-48213", "hook_event_name": "PreCompact", "trigger": trigger})

    result = _run_hook_command(_readiness_hook_command("PreCompact"), payload, state_dir, host_dir)

    assert result.returncode == 0, f"hook failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    marker = json.loads((state_dir / COMPACTING_MARKER_FILENAME).read_text())
    assert set(marker) == {"trigger", "started_at"}
    assert marker["trigger"] == trigger
    assert re.fullmatch(_UTC_HOOK_TIMESTAMP_PATTERN, marker["started_at"])
    assert not (state_dir / f"{COMPACTING_MARKER_FILENAME}.tmp").exists()
    _assert_single_activity_event(host_dir)


@_REQUIRES_JQ
def test_post_compact_hook_records_last_compaction_removes_marker_and_emits_one_activity_event(
    tmp_path: Path,
) -> None:
    state_dir, host_dir = _make_state_and_host_dirs(tmp_path)
    (state_dir / COMPACTING_MARKER_FILENAME).write_text('{"trigger": "auto", "started_at": "x"}\n')
    payload = json.dumps(
        {
            "session_id": "sess-compaction-48213",
            "hook_event_name": "PostCompact",
            "trigger": "auto",
            "compact_summary": "Summary of the work so far.",
        }
    )

    result = _run_hook_command(_readiness_hook_command("PostCompact"), payload, state_dir, host_dir)

    assert result.returncode == 0, f"hook failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    assert not (state_dir / COMPACTING_MARKER_FILENAME).exists()
    last_compaction = json.loads((state_dir / LAST_COMPACTION_FILENAME).read_text())
    assert set(last_compaction) == {"trigger", "ended_at"}
    assert last_compaction["trigger"] == "auto"
    assert re.fullmatch(_UTC_HOOK_TIMESTAMP_PATTERN, last_compaction["ended_at"])
    assert not (state_dir / f"{LAST_COMPACTION_FILENAME}.tmp").exists()
    _assert_single_activity_event(host_dir)


@_REQUIRES_JQ
@pytest.mark.parametrize(
    "event_name, written_filename",
    [("PreCompact", COMPACTING_MARKER_FILENAME), ("PostCompact", LAST_COMPACTION_FILENAME)],
)
@pytest.mark.parametrize(
    "payload",
    [
        json.dumps({"session_id": "sess-compaction-48213"}),
        json.dumps({"session_id": "sess-compaction-48213", "trigger": 'x", "injected": "y'}),
        "not json at all",
        "",
    ],
)
def test_compaction_hooks_record_unknown_trigger_for_missing_or_unexpected_trigger(
    tmp_path: Path, event_name: str, written_filename: str, payload: str
) -> None:
    state_dir, host_dir = _make_state_and_host_dirs(tmp_path)

    result = _run_hook_command(_readiness_hook_command(event_name), payload, state_dir, host_dir)

    assert result.returncode == 0, f"hook failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    written = json.loads((state_dir / written_filename).read_text())
    assert written["trigger"] == "unknown"
    assert "injected" not in written


@_REQUIRES_JQ
@pytest.mark.parametrize("shell", ["bash", "sh"])
def test_post_compact_hook_parses_payload_whose_summary_contains_escaped_newlines(tmp_path: Path, shell: str) -> None:
    """A compact_summary with JSON-escaped newlines must not corrupt the payload.

    Run under ``sh`` too, whose ``echo`` (dash on Linux, macOS sh) expands backslash escapes.
    """
    state_dir, host_dir = _make_state_and_host_dirs(tmp_path)
    payload = json.dumps(
        {
            "session_id": "sess-compaction-48213",
            "hook_event_name": "PostCompact",
            "trigger": "manual",
            "compact_summary": "Line one\nLine two\\with a backslash\n\tIndented line",
        }
    )
    assert "\\n" in payload

    result = _run_hook_command(_readiness_hook_command("PostCompact"), payload, state_dir, host_dir, shell=shell)

    assert result.returncode == 0, f"hook failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    assert json.loads((state_dir / LAST_COMPACTION_FILENAME).read_text())["trigger"] == "manual"


@pytest.mark.parametrize(
    "event_name, written_filename",
    [("PreCompact", COMPACTING_MARKER_FILENAME), ("PostCompact", LAST_COMPACTION_FILENAME)],
)
def test_compaction_hooks_exit_zero_and_record_unknown_when_jq_is_unavailable(
    tmp_path: Path, event_name: str, written_filename: str
) -> None:
    """Without jq the hooks still succeed."""
    state_dir, host_dir = _make_state_and_host_dirs(tmp_path)
    tools_dir = tmp_path / "tools-without-jq"
    tools_dir.mkdir()
    for tool in ("cat", "date", "mv", "rm", "mkdir", "head", "xxd"):
        tool_path = shutil.which(tool)
        assert tool_path is not None, f"{tool} is required on PATH"
        (tools_dir / tool).symlink_to(tool_path)
    bash_path = shutil.which("bash")
    assert bash_path is not None
    payload = json.dumps({"session_id": "sess-compaction-48213", "trigger": "manual"})

    result = _run_hook_command(
        _readiness_hook_command(event_name), payload, state_dir, host_dir, shell=bash_path, path=str(tools_dir)
    )

    assert result.returncode == 0, f"hook failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    assert json.loads((state_dir / written_filename).read_text())["trigger"] == "unknown"
    _assert_single_activity_event(host_dir)


@pytest.mark.parametrize("event_name", ["PreCompact", "PostCompact"])
def test_compaction_hooks_exit_zero_when_state_and_host_dirs_are_unwritable(tmp_path: Path, event_name: str) -> None:
    """Every write failing (marker, last_compaction.json and the activity event) still exits 0."""
    regular_file = tmp_path / "not-a-directory"
    regular_file.write_text("")
    payload = json.dumps({"session_id": "sess-compaction-48213", "trigger": "auto"})

    result = _run_hook_command(
        _readiness_hook_command(event_name), payload, regular_file / "agent", regular_file / "host"
    )

    assert result.returncode == 0, f"hook failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    assert result.stderr != ""


@_REQUIRES_JQ
@pytest.mark.parametrize("source, should_remove", [("startup", True), ("resume", True), ("compact", False)])
def test_session_start_hook_removes_stale_compacting_marker_on_startup_and_resume(
    tmp_path: Path, source: str, should_remove: bool
) -> None:
    """A fresh Claude process clears a marker stranded by a cancelled or crashed compaction."""
    state_dir, host_dir = _make_state_and_host_dirs(tmp_path)
    marker = state_dir / COMPACTING_MARKER_FILENAME
    marker.write_text('{"trigger": "manual", "started_at": "2026-10-06T12:00:00.000000000Z"}\n')
    payload = json.dumps({"session_id": "sess-compaction-48213", "source": source})

    result = _run_hook_command(_readiness_hook_command("SessionStart", hook_index=4), payload, state_dir, host_dir)

    assert result.returncode == 0, f"hook failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    assert marker.exists() != should_remove


def test_user_prompt_submit_hook_removes_the_last_turn_end_as_it_opens_a_turn(tmp_path: Path) -> None:
    state_dir, host_dir = _make_state_and_host_dirs(tmp_path)
    (state_dir / "turn_end").write_text(FAILED_TURN_END_LINE + "\n")
    payload = json.dumps({"session_id": "sess-compaction-48213", "prompt": "next"})

    result = _run_hook_command(_readiness_hook_command("UserPromptSubmit"), payload, state_dir, host_dir)

    assert result.returncode == 0, f"hook failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    assert (state_dir / "active").exists()
    assert not (state_dir / "turn_end").exists()


def _only_hook_command(hooks_config: dict[str, Any], event_name: str) -> str:
    """The command of a hooks config that holds a single hook, under ``event_name``."""
    return hooks_config["hooks"][event_name][0]["hooks"][0]["command"]


_STALE_MNGR_HOOK_COMMAND = SESSION_GUARD + "echo stale-mngr-hook-51734"
_USER_HOOK_COMMAND = "echo user-hook-51734"
_PLUGIN_MODULE_HOOK_COMMAND = SESSION_GUARD + "exec uv run python -m imbue.some_plugin_51734.hooks.spawn"
_AUTO_ALLOW_HOOK_COMMAND = _only_hook_command(build_permission_auto_allow_hooks_config(), "PermissionRequest")
_CREDENTIAL_SYNC_HOOK_COMMAND = _only_hook_command(build_credential_sync_hooks_config(), "Notification")
_READINESS_HOOKS: dict[str, Any] = build_readiness_hooks_config(is_permission_auto_allow_enabled=False)["hooks"]
_PERMISSION_MARKER_HOOK_COMMAND = MAIN_SESSION_ONLY_GUARD + 'touch "$MNGR_AGENT_STATE_DIR/permissions_waiting"'


def _command_hook_group(*commands: str, matcher: str | None = None) -> dict[str, Any]:
    """A hook group running each command, under ``matcher`` when one is given."""
    hook_group: dict[str, Any] = {"hooks": [{"type": "command", "command": command} for command in commands]}
    return hook_group if matcher is None else {"matcher": matcher, **hook_group}


def _build_mngr_hooks(*, is_credential_sync_enabled: bool, is_permission_auto_allow_enabled: bool) -> dict[str, Any]:
    """The ``hooks`` value of a settings file holding only mngr's hooks for these options."""
    hook_configs = build_mngr_hook_configs_for_options(
        is_credential_sync_enabled=is_credential_sync_enabled,
        is_permission_auto_allow_enabled=is_permission_auto_allow_enabled,
    )
    return fold_hook_configs({}, hook_configs)["hooks"]


_EVERY_OPTION_COMBINATION = pytest.mark.parametrize(
    ("is_credential_sync_enabled", "is_permission_auto_allow_enabled"),
    [(False, False), (True, False), (False, True), (True, True)],
)

# Stale mngr hooks, hooks mngr did not write, a group mixing both and events mngr does not use.
_MESSY_LIVE_HOOKS: dict[str, Any] = {
    "PreToolUse": [_command_hook_group(_PLUGIN_MODULE_HOOK_COMMAND, matcher="Agent")],
    "Stop": [_command_hook_group(_USER_HOOK_COMMAND), _command_hook_group(_STALE_MNGR_HOOK_COMMAND)],
    "SessionStart": [_command_hook_group(_STALE_MNGR_HOOK_COMMAND, _USER_HOOK_COMMAND, matcher="startup")],
    "PermissionRequest": [_command_hook_group(_AUTO_ALLOW_HOOK_COMMAND, matcher="*")],
    "SubagentStop": [_command_hook_group(_STALE_MNGR_HOOK_COMMAND)],
    "SessionEnd": [],
}

# The user's own hooks, on events mngr also uses and on one it does not.
_HOME_HOOKS: dict[str, Any] = {
    "SubagentStop": [_command_hook_group("echo home-subagent-stop-51734")],
    "Stop": [_command_hook_group("echo home-stop-51734")],
    "Notification": [_command_hook_group("echo home-notification-51734", matcher="idle_prompt")],
    "PermissionRequest": [_command_hook_group("echo home-permission-51734", matcher="Bash")],
}
_PATCHED_STOP_GROUP = _command_hook_group("echo patched-stop-51734")
_PATCHED_PRE_TOOL_USE_GROUP = _command_hook_group("echo patched-pre-tool-use-51734", matcher="Bash")


def _build_created_hooks(
    home_hooks: dict[str, Any], *, is_credential_sync_enabled: bool, is_permission_auto_allow_enabled: bool
) -> dict[str, Any]:
    """The ``hooks`` value a create writes: mngr's hooks folded onto ``home_hooks``, then the patched groups."""
    hook_configs = build_mngr_hook_configs_for_options(
        is_credential_sync_enabled=is_credential_sync_enabled,
        is_permission_auto_allow_enabled=is_permission_auto_allow_enabled,
    )
    hooks = fold_hook_configs({"hooks": home_hooks}, hook_configs)["hooks"]
    return {**hooks, "Stop": [*hooks["Stop"], _PATCHED_STOP_GROUP], "PreToolUse": [_PATCHED_PRE_TOOL_USE_GROUP]}


# An agent's own config dir settings after its mngr hooks went stale: home groups, mngr's, then a patched group.
_STALE_CONFIG_DIR_LIVE_HOOKS: dict[str, Any] = {
    "SubagentStop": _HOME_HOOKS["SubagentStop"],
    "Stop": [*_HOME_HOOKS["Stop"], _command_hook_group(_STALE_MNGR_HOOK_COMMAND), _PATCHED_STOP_GROUP],
    "Notification": [
        *_HOME_HOOKS["Notification"],
        _command_hook_group(_STALE_MNGR_HOOK_COMMAND, matcher="idle_prompt"),
        _command_hook_group(_CREDENTIAL_SYNC_HOOK_COMMAND + "; true", matcher="auth_success"),
    ],
    "PermissionRequest": [
        *_HOME_HOOKS["PermissionRequest"],
        _command_hook_group(_STALE_MNGR_HOOK_COMMAND),
        _command_hook_group(_AUTO_ALLOW_HOOK_COMMAND + "; true", matcher="*"),
    ],
}


# The readiness hooks of an agent without auto-allow, with the auto-allow hook merged in after them.
_UNMATCHED_MARKER_WITH_AUTO_ALLOW_LIVE_HOOKS: dict[str, Any] = fold_hook_configs(
    {}, [{"hooks": _READINESS_HOOKS}, build_permission_auto_allow_hooks_config()]
)["hooks"]


@_EVERY_OPTION_COMBINATION
def test_build_mngr_hook_configs_for_options_builds_each_optional_hook_only_when_enabled(
    is_credential_sync_enabled: bool, is_permission_auto_allow_enabled: bool
) -> None:
    hooks = _build_mngr_hooks(
        is_credential_sync_enabled=is_credential_sync_enabled,
        is_permission_auto_allow_enabled=is_permission_auto_allow_enabled,
    )

    assert has_credential_sync_hook(hooks) is is_credential_sync_enabled
    assert has_permission_auto_allow_hook(hooks) is is_permission_auto_allow_enabled
    assert hooks["Stop"] == _READINESS_HOOKS["Stop"]


def test_build_readiness_hooks_config_with_auto_allow_differs_only_in_its_waiting_marker_hooks() -> None:
    hooks = build_readiness_hooks_config(is_permission_auto_allow_enabled=True)["hooks"]

    (hook_group,) = hooks["PermissionRequest"]
    assert hook_group["matcher"] == "AskUserQuestion|ExitPlanMode"
    idle_hook_group, prompt_hook_group = hooks["Notification"]
    assert prompt_hook_group == _command_hook_group(_PERMISSION_MARKER_HOOK_COMMAND, matcher="permission_prompt")
    assert {
        **hooks,
        "PermissionRequest": [{"hooks": hook_group["hooks"]}],
        "Notification": [idle_hook_group],
    } == _READINESS_HOOKS


def _get_commands_claude_runs_for(hook_groups: Sequence[Mapping[str, Any]], match_query: str) -> list[str]:
    """The commands of the groups whose matcher is absent, ``*`` or a ``|``-separated list naming ``match_query``."""
    return [
        hook_entry["command"]
        for hook_group in hook_groups
        if hook_group.get("matcher") in (None, "*") or match_query in hook_group["matcher"].split("|")
        for hook_entry in hook_group["hooks"]
    ]


@pytest.mark.parametrize(
    ("is_permission_auto_allow_enabled", "tool_name", "is_marker_created"),
    [
        pytest.param(False, "Bash", True, id="tool_without_auto_allow"),
        pytest.param(False, "AskUserQuestion", True, id="question_without_auto_allow"),
        pytest.param(True, "Bash", False, id="auto_allowed_tool"),
        pytest.param(True, "mcp__server_51734__tool", False, id="auto_allowed_mcp_tool"),
        pytest.param(True, "AskUserQuestion", True, id="question_with_auto_allow"),
        pytest.param(True, "ExitPlanMode", True, id="plan_approval_with_auto_allow"),
    ],
)
def test_permission_request_creates_the_waiting_marker_only_for_a_request_the_allow_hook_leaves_open(
    is_permission_auto_allow_enabled: bool, tool_name: str, is_marker_created: bool
) -> None:
    hooks = _build_mngr_hooks(
        is_credential_sync_enabled=False, is_permission_auto_allow_enabled=is_permission_auto_allow_enabled
    )

    commands = _get_commands_claude_runs_for(hooks["PermissionRequest"], tool_name)

    assert (_PERMISSION_MARKER_HOOK_COMMAND in commands) is is_marker_created
    assert (_AUTO_ALLOW_HOOK_COMMAND in commands) is is_permission_auto_allow_enabled


@_EVERY_OPTION_COMBINATION
def test_permission_prompt_notification_creates_the_waiting_marker_only_with_auto_allow(
    is_credential_sync_enabled: bool, is_permission_auto_allow_enabled: bool
) -> None:
    hooks = _build_mngr_hooks(
        is_credential_sync_enabled=is_credential_sync_enabled,
        is_permission_auto_allow_enabled=is_permission_auto_allow_enabled,
    )

    commands = _get_commands_claude_runs_for(hooks["Notification"], "permission_prompt")

    assert (_PERMISSION_MARKER_HOOK_COMMAND in commands) is is_permission_auto_allow_enabled


def test_is_mngr_hook_entry_recognizes_every_hook_entry_mngr_builds() -> None:
    hooks = _build_mngr_hooks(is_credential_sync_enabled=True, is_permission_auto_allow_enabled=True)

    unrecognized_entries = [
        hook_entry
        for hook_groups in hooks.values()
        for hook_group in hook_groups
        for hook_entry in hook_group["hooks"]
        if not is_mngr_hook_entry(hook_entry, hook_group)
    ]

    assert unrecognized_entries == []


@pytest.mark.parametrize(
    ("hook_entry", "hook_group_matcher", "expected"),
    [
        pytest.param({"type": "command", "command": _STALE_MNGR_HOOK_COMMAND}, None, True, id="stale_readiness_hook"),
        pytest.param({"type": "command", "command": _USER_HOOK_COMMAND}, None, False, id="user_hook"),
        pytest.param(
            {"type": "command", "command": _USER_HOOK_COMMAND + "; " + SESSION_GUARD},
            None,
            False,
            id="guard_not_at_the_start",
        ),
        pytest.param({"type": "command", "command": _PLUGIN_MODULE_HOOK_COMMAND}, "Agent", False, id="plugin_module"),
        pytest.param({"type": "command", "command": _AUTO_ALLOW_HOOK_COMMAND}, "*", True, id="auto_allow"),
        pytest.param({"type": "command", "command": _AUTO_ALLOW_HOOK_COMMAND}, "Bash", False, id="scoped_allow"),
        pytest.param({"type": "command", "command": _AUTO_ALLOW_HOOK_COMMAND}, None, False, id="allow_no_matcher"),
        pytest.param(
            {"type": "command", "command": _CREDENTIAL_SYNC_HOOK_COMMAND}, "auth_success", True, id="credential_sync"
        ),
        pytest.param({"type": "prompt", "prompt": "Is this safe?"}, None, False, id="entry_without_a_command"),
        pytest.param("not-an-object", None, False, id="entry_that_is_not_an_object"),
    ],
)
def test_is_mngr_hook_entry_tells_mngrs_hooks_from_the_rest(
    hook_entry: Any, hook_group_matcher: str | None, expected: bool
) -> None:
    matcher_fields = {} if hook_group_matcher is None else {"matcher": hook_group_matcher}

    assert is_mngr_hook_entry(hook_entry, {**matcher_fields, "hooks": [hook_entry]}) is expected


def test_has_permission_auto_allow_hook_ignores_an_allow_hook_scoped_to_one_tool() -> None:
    hooks = {"PermissionRequest": [_command_hook_group(_AUTO_ALLOW_HOOK_COMMAND, matcher="Bash")]}

    assert has_permission_auto_allow_hook(hooks) is False


@pytest.mark.parametrize(
    ("hooks", "expected"),
    [
        pytest.param({}, False, id="empty"),
        pytest.param({"Stop": [{"matcher": "startup"}]}, False, id="group_without_entries"),
        pytest.param(_HOME_HOOKS, False, id="user_hooks"),
        pytest.param(
            {"PreToolUse": [_command_hook_group(_PLUGIN_MODULE_HOOK_COMMAND, matcher="Agent")]},
            False,
            id="plugin_module_hook",
        ),
        pytest.param(
            {"PermissionRequest": [_command_hook_group(_AUTO_ALLOW_HOOK_COMMAND, matcher="Bash")]},
            False,
            id="scoped_allow_hook",
        ),
        pytest.param(
            {"Stop": [_command_hook_group(_USER_HOOK_COMMAND, _STALE_MNGR_HOOK_COMMAND)]}, True, id="stale_mngr_hook"
        ),
        pytest.param(
            {"PermissionRequest": [_command_hook_group(_AUTO_ALLOW_HOOK_COMMAND, matcher="*")]}, True, id="auto_allow"
        ),
        pytest.param(
            {"Notification": [_command_hook_group(_CREDENTIAL_SYNC_HOOK_COMMAND, matcher="auth_success")]},
            True,
            id="credential_sync",
        ),
        pytest.param(_STALE_CONFIG_DIR_LIVE_HOOKS, True, id="stale_config_dir_layout"),
    ],
)
def test_has_mngr_hook_entry_finds_an_entry_of_mngrs_in_any_group(hooks: dict[str, Any], expected: bool) -> None:
    assert has_mngr_hook_entry(hooks) is expected


def test_rebuild_hooks_builds_only_the_readiness_hooks_from_an_empty_value() -> None:
    assert rebuild_hooks_keeping_agent_options({}) == _READINESS_HOOKS


@_EVERY_OPTION_COMBINATION
def test_rebuild_hooks_returns_the_hooks_mngr_just_built_unchanged(
    is_credential_sync_enabled: bool, is_permission_auto_allow_enabled: bool
) -> None:
    hooks = _build_mngr_hooks(
        is_credential_sync_enabled=is_credential_sync_enabled,
        is_permission_auto_allow_enabled=is_permission_auto_allow_enabled,
    )

    rebuilt_hooks = rebuild_hooks_keeping_agent_options(hooks)

    assert rebuilt_hooks == hooks
    assert list(rebuilt_hooks) == list(hooks)


def test_rebuild_hooks_replaces_an_older_optional_hook_with_this_version_of_it() -> None:
    older_auto_allow_group = {
        "matcher": "*",
        "hooks": [{"type": "command", "command": _AUTO_ALLOW_HOOK_COMMAND + "; true", "timeout": 9}],
    }

    rebuilt_hooks = rebuild_hooks_keeping_agent_options({"PermissionRequest": [older_auto_allow_group]})

    assert rebuilt_hooks == _build_mngr_hooks(is_credential_sync_enabled=False, is_permission_auto_allow_enabled=True)


def test_rebuild_hooks_narrows_an_unmatched_permission_marker_hook_that_sits_next_to_the_auto_allow_hook() -> None:
    rebuilt_hooks = rebuild_hooks_keeping_agent_options(_UNMATCHED_MARKER_WITH_AUTO_ALLOW_LIVE_HOOKS)

    assert _get_commands_claude_runs_for(rebuilt_hooks["PermissionRequest"], "Bash") == [_AUTO_ALLOW_HOOK_COMMAND]
    assert _get_commands_claude_runs_for(rebuilt_hooks["Notification"], "permission_prompt") == [
        _PERMISSION_MARKER_HOOK_COMMAND
    ]
    assert rebuilt_hooks == _build_mngr_hooks(is_credential_sync_enabled=False, is_permission_auto_allow_enabled=True)
    assert list(rebuilt_hooks) == list(_UNMATCHED_MARKER_WITH_AUTO_ALLOW_LIVE_HOOKS)


def test_rebuild_hooks_widens_a_narrowed_permission_marker_hook_left_without_the_auto_allow_hook() -> None:
    narrowed_hooks = build_readiness_hooks_config(is_permission_auto_allow_enabled=True)["hooks"]

    assert rebuild_hooks_keeping_agent_options(narrowed_hooks) == _READINESS_HOOKS


def test_rebuild_hooks_drops_stale_mngr_hooks_and_keeps_every_other_one_and_the_order_of_live_events() -> None:
    rebuilt_hooks = rebuild_hooks_keeping_agent_options(_MESSY_LIVE_HOOKS)

    mngr_hooks = _build_mngr_hooks(is_credential_sync_enabled=False, is_permission_auto_allow_enabled=True)
    assert rebuilt_hooks == {
        **mngr_hooks,
        "PreToolUse": [_command_hook_group(_PLUGIN_MODULE_HOOK_COMMAND, matcher="Agent")],
        "Stop": [_command_hook_group(_USER_HOOK_COMMAND), *mngr_hooks["Stop"]],
        "SessionStart": [*mngr_hooks["SessionStart"], _command_hook_group(_USER_HOOK_COMMAND, matcher="startup")],
        "SessionEnd": [],
    }
    kept_live_event_names = ["PreToolUse", "Stop", "SessionStart", "PermissionRequest", "SessionEnd"]
    new_event_names = [event_name for event_name in mngr_hooks if event_name not in kept_live_event_names]
    assert list(rebuilt_hooks) == [*kept_live_event_names, *new_event_names]


def test_rebuild_hooks_appends_mngrs_groups_to_an_event_that_holds_none_of_its_entries() -> None:
    scoped_allow_group = _command_hook_group(_AUTO_ALLOW_HOOK_COMMAND, matcher="Bash")
    user_stop_group = _command_hook_group(_USER_HOOK_COMMAND)

    rebuilt_hooks = rebuild_hooks_keeping_agent_options(
        {"PermissionRequest": [scoped_allow_group], "Stop": [user_stop_group], "PostCompact": []}
    )

    assert rebuilt_hooks["PermissionRequest"] == [scoped_allow_group, *_READINESS_HOOKS["PermissionRequest"]]
    assert rebuilt_hooks["Stop"] == [user_stop_group, *_READINESS_HOOKS["Stop"]]
    assert rebuilt_hooks["PostCompact"] == _READINESS_HOOKS["PostCompact"]


@_EVERY_OPTION_COMBINATION
@pytest.mark.parametrize(
    "home_hooks", [pytest.param({}, id="managed_file_layout"), pytest.param(_HOME_HOOKS, id="config_dir_layout")]
)
def test_rebuild_hooks_returns_each_layout_a_create_writes_unchanged(
    home_hooks: dict[str, Any], is_credential_sync_enabled: bool, is_permission_auto_allow_enabled: bool
) -> None:
    created_hooks = _build_created_hooks(
        home_hooks,
        is_credential_sync_enabled=is_credential_sync_enabled,
        is_permission_auto_allow_enabled=is_permission_auto_allow_enabled,
    )

    rebuilt_hooks = rebuild_hooks_keeping_agent_options(created_hooks)

    assert rebuilt_hooks == created_hooks
    assert list(rebuilt_hooks) == list(created_hooks)


def test_rebuild_hooks_replaces_stale_mngr_groups_between_the_home_and_the_patched_groups() -> None:
    rebuilt_hooks = rebuild_hooks_keeping_agent_options(_STALE_CONFIG_DIR_LIVE_HOOKS)

    mngr_hooks = _build_mngr_hooks(is_credential_sync_enabled=True, is_permission_auto_allow_enabled=True)
    assert rebuilt_hooks == {
        **mngr_hooks,
        "SubagentStop": _HOME_HOOKS["SubagentStop"],
        "Stop": [*_HOME_HOOKS["Stop"], *mngr_hooks["Stop"], _PATCHED_STOP_GROUP],
        "Notification": [*_HOME_HOOKS["Notification"], *mngr_hooks["Notification"]],
        "PermissionRequest": [*_HOME_HOOKS["PermissionRequest"], *mngr_hooks["PermissionRequest"]],
    }
    new_event_names = [event_name for event_name in mngr_hooks if event_name not in _STALE_CONFIG_DIR_LIVE_HOOKS]
    assert list(rebuilt_hooks) == [*_STALE_CONFIG_DIR_LIVE_HOOKS, *new_event_names]


@pytest.mark.parametrize(
    "live_hooks",
    [
        pytest.param(_MESSY_LIVE_HOOKS, id="messy"),
        pytest.param(_STALE_CONFIG_DIR_LIVE_HOOKS, id="stale_config_dir_layout"),
        pytest.param(_UNMATCHED_MARKER_WITH_AUTO_ALLOW_LIVE_HOOKS, id="unmatched_marker_with_auto_allow"),
        pytest.param(
            _build_created_hooks({}, is_credential_sync_enabled=True, is_permission_auto_allow_enabled=True),
            id="managed_file_layout",
        ),
        pytest.param(
            _build_created_hooks(_HOME_HOOKS, is_credential_sync_enabled=True, is_permission_auto_allow_enabled=True),
            id="config_dir_layout",
        ),
    ],
)
def test_rebuild_hooks_is_idempotent_and_leaves_its_input_alone(live_hooks: dict[str, Any]) -> None:
    live_hooks_before = copy.deepcopy(live_hooks)

    rebuilt_hooks = rebuild_hooks_keeping_agent_options(live_hooks)
    rebuilt_again_hooks = rebuild_hooks_keeping_agent_options(rebuilt_hooks)

    assert rebuilt_again_hooks == rebuilt_hooks
    assert list(rebuilt_again_hooks) == list(rebuilt_hooks)
    assert live_hooks == live_hooks_before


_STREAM_INIT_LINE = json.dumps({"type": "system", "subtype": "init", "session_id": "session-80342"})
_STREAM_RESULT_LINE = json.dumps({"type": "result", "subtype": "success", "result": ""})
_SETTINGS_VALUE = "settings-value-80342"
_USER_SETTINGS: dict[str, Any] = {"model": _SETTINGS_VALUE}
_USER_SETTINGS_SOURCE: dict[str, Any] = {"source": "userSettings", "settings": _USER_SETTINGS}


def _build_get_settings_success_line(resolved_settings: Any) -> str:
    return build_get_settings_answer_line(
        GET_SETTINGS_REQUEST_ID, {"subtype": "success", "response": resolved_settings}
    )


def test_parse_settings_sources_returns_the_sources_of_its_answer_among_other_stream_lines_in_order() -> None:
    sources: list[dict[str, Any]] = [
        _USER_SETTINGS_SOURCE,
        {"source": "projectSettings", "settings": {}},
        {
            "source": "localSettings",
            "settings": {"statusLine": {"type": "command", "command": "echo local-status-line-80342"}},
        },
        {"source": "flagSettings", "settings": {"hooks": {"Stop": []}}},
    ]
    answer_to_another_request = build_get_settings_answer_line(
        "another-request-80342",
        {"subtype": "success", "response": {"sources": [{"source": "policySettings", "settings": {}}]}},
    )
    output_lines = [
        _STREAM_INIT_LINE,
        "",
        answer_to_another_request,
        _build_get_settings_success_line({"effective": {"model": "opus"}, "sources": sources, "applied": {}}),
        _STREAM_RESULT_LINE,
    ]

    parsed_sources = parse_settings_sources("\n".join(output_lines) + "\n")

    assert parsed_sources == tuple(
        ClaudeSettingsSource(source=source["source"], settings=source["settings"]) for source in sources
    )


@pytest.mark.parametrize(
    ("get_settings_output", "expected_message"),
    [
        pytest.param(
            build_get_settings_answer_line(
                GET_SETTINGS_REQUEST_ID,
                {"subtype": "error", "error": "Unsupported control request subtype: get_settings"},
            ),
            "claude refused the get_settings request: 'Unsupported control request subtype: get_settings'",
            id="error_answer",
        ),
        pytest.param(
            "\n".join(
                [
                    _STREAM_INIT_LINE,
                    _build_get_settings_success_line({"sources": [_USER_SETTINGS_SOURCE]})[:-2],
                    _build_get_settings_success_line({"sources": []}),
                ]
            ),
            "claude printed a line that is not JSON",
            id="cut_off_line_before_the_answer",
        ),
        pytest.param(
            build_get_settings_answer_line(
                "another-request-80342", {"subtype": "success", "response": {"sources": [_USER_SETTINGS_SOURCE]}}
            ),
            "claude printed no answer to the get_settings request (output lines: 1)",
            id="answer_to_another_request_only",
        ),
        pytest.param("", "claude printed no answer to the get_settings request (output lines: 0)", id="no_output"),
        pytest.param(
            "\n".join([_STREAM_INIT_LINE, _STREAM_RESULT_LINE]),
            "claude printed no answer to the get_settings request (output lines: 2)",
            id="no_answer_among_the_stream_lines",
        ),
        pytest.param(
            _build_get_settings_success_line({"effective": {}, "sources": {"userSettings": _USER_SETTINGS}}),
            "claude's get_settings answer lists no settings sources",
            id="sources_is_an_object",
        ),
        pytest.param(
            _build_get_settings_success_line({"effective": {}, "sources": "userSettings"}),
            "claude's get_settings answer lists no settings sources",
            id="sources_is_a_string",
        ),
        pytest.param(
            _build_get_settings_success_line({"effective": {}}),
            "claude's get_settings answer lists no settings sources",
            id="sources_is_missing",
        ),
        pytest.param(
            _build_get_settings_success_line(None),
            "claude's get_settings answer lists no settings sources",
            id="resolved_settings_are_missing",
        ),
        pytest.param(
            _build_get_settings_success_line({"sources": [_USER_SETTINGS_SOURCE, {"settings": _USER_SETTINGS}]}),
            "claude listed a settings source without a name and settings; its keys: ['settings']",
            id="source_without_a_name",
        ),
        pytest.param(
            _build_get_settings_success_line({"sources": [{"source": "userSettings"}]}),
            "claude listed a settings source without a name and settings; its keys: ['source']",
            id="source_without_settings",
        ),
        pytest.param(
            _build_get_settings_success_line({"sources": [{"source": "userSettings", "settings": [_SETTINGS_VALUE]}]}),
            "claude listed a settings source without a name and settings; its keys: ['settings', 'source']",
            id="source_settings_are_a_list",
        ),
        pytest.param(
            _build_get_settings_success_line({"sources": [_SETTINGS_VALUE]}),
            "claude listed a settings source that is not an object but a str",
            id="source_is_a_string",
        ),
    ],
)
def test_parse_settings_sources_raises_without_quoting_the_settings_when_claude_does_not_answer_with_its_sources(
    get_settings_output: str, expected_message: str
) -> None:
    with pytest.raises(ClaudeSettingsQueryError) as exc_info:
        parse_settings_sources(get_settings_output)

    assert expected_message in str(exc_info.value)
    assert _SETTINGS_VALUE not in str(exc_info.value)
