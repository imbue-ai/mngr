from imbue.imbue_common.pure import pure


@pure
def collapse_home(path: str, home_dir: str) -> str:
    """``path`` with the home directory written as ``~``, the way the user typed it."""
    if home_dir and (path == home_dir or path.startswith(f"{home_dir}/")):
        return f"~{path[len(home_dir) :]}"
    return path
