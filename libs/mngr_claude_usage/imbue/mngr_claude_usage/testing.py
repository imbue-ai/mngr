from pathlib import Path


def isolated_mode_settings_paths(work_dir: Path, config_dir: Path) -> tuple[Path, ...]:
    """The settings files an isolated-mode agent's claude reads, highest precedence first."""
    claude_dir = work_dir / ".claude"
    return (claude_dir / "settings.local.json", claude_dir / "settings.json", config_dir / "settings.json")
