import re
import subprocess
import textwrap
from pathlib import Path

import pytest

from imbue.imbue_common.ratchet_testing.common_ratchets import PREVENT_BARE_TMUX_TARGETS
from imbue.imbue_common.ratchet_testing.common_ratchets import PREVENT_INLINE_IMPORTS
from imbue.imbue_common.ratchet_testing.common_ratchets import PREVENT_TRAILING_COMMENTS
from imbue.imbue_common.ratchet_testing.common_ratchets import PREVENT_YAML_USAGE
from imbue.imbue_common.ratchet_testing.common_ratchets import check_ratchet_rule

_BARE_TMUX_TARGET_PATTERN = re.compile(PREVENT_BARE_TMUX_TARGETS.pattern_string, re.MULTILINE)
_INLINE_IMPORT_PATTERN = re.compile(PREVENT_INLINE_IMPORTS.pattern_string, re.MULTILINE)
_YAML_USAGE_PATTERN = re.compile(PREVENT_YAML_USAGE.pattern_string, re.MULTILINE)


def _commit_module(git_repo: Path, source: str) -> None:
    (git_repo / "module.py").write_text(textwrap.dedent(source).lstrip("\n"))
    subprocess.run(["git", "add", "."], cwd=git_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "add module"], cwd=git_repo, check=True, capture_output=True)


def test_trailing_comment_rule_finds_a_comment_after_code(git_repo: Path) -> None:
    _commit_module(
        git_repo,
        """
        def f() -> int:
            value = 1  # the answer
            return value
        """,
    )

    chunks = check_ratchet_rule(PREVENT_TRAILING_COMMENTS, git_repo)

    assert len(chunks) == 1
    assert chunks[0].start_line == 2


def test_trailing_comment_rule_ignores_a_hex_colour_closing_a_string_literal(git_repo: Path) -> None:
    _commit_module(
        git_repo,
        """
        def f(body: str) -> None:
            assert "background: #e9ecd9" in body
            assert 'color: #FFF' in body
        """,
    )

    assert check_ratchet_rule(PREVENT_TRAILING_COMMENTS, git_repo) == ()


def test_trailing_comment_rule_ignores_a_name_closing_a_string_literal_but_not_a_comment_that_quotes(
    git_repo: Path,
) -> None:
    _commit_module(
        git_repo,
        """
        def f() -> tuple[str, str, int]:
            selector = '#storage option[value="OWN"]:not([disabled]), #storage-notice'
            window_title = "#S  #T"
            value = 1  # the "answer"
            return selector, window_title, value
        """,
    )

    chunks = check_ratchet_rule(PREVENT_TRAILING_COMMENTS, git_repo)

    assert [chunk.start_line for chunk in chunks] == [4]


def test_trailing_comment_rule_exempts_a_bare_noqa_directive_but_not_prose_after_one(git_repo: Path) -> None:
    _commit_module(
        git_repo,
        """
        def f() -> None:
            bare = 1  # noqa
            coded = 2  # noqa: E501
            several = 3  # noqa: E501, B009
            explained = 4  # noqa: BLE001 -- the exception class is the measurement
        """,
    )

    chunks = check_ratchet_rule(PREVENT_TRAILING_COMMENTS, git_repo)

    assert [chunk.start_line for chunk in chunks] == [5]


def test_trailing_comment_rule_ignores_a_scoped_bandit_suppression(git_repo: Path) -> None:
    _commit_module(
        git_repo,
        """
        def f() -> int:
            return eval("1")  # nosec B307
        """,
    )

    assert check_ratchet_rule(PREVENT_TRAILING_COMMENTS, git_repo) == ()


def test_trailing_comment_rule_finds_a_bare_bandit_suppression(git_repo: Path) -> None:
    _commit_module(
        git_repo,
        """
        def f() -> int:
            return eval("1")  # nosec
        """,
    )

    chunks = check_ratchet_rule(PREVENT_TRAILING_COMMENTS, git_repo)

    assert len(chunks) == 1
    assert chunks[0].start_line == 2


@pytest.mark.parametrize(
    "line",
    [
        'while tmux has-session -t "$SESSION_NAME" 2>/dev/null; do',
        "tmux send-keys -t 'mngr-agent' Enter",
        'tmux kill-session -t "${NAME}"',
        'tmux has-session -t "$1"',
    ],
)
def test_bare_tmux_target_rule_flags_name_targets_without_exact_match(line: str) -> None:
    assert _BARE_TMUX_TARGET_PATTERN.search(line) is not None


@pytest.mark.parametrize(
    "line",
    [
        'while tmux has-session -t "=$SESSION_NAME" 2>/dev/null; do',
        'while [ -n "$SESSION_ID" ] && tmux has-session -t "$SESSION_ID" 2>/dev/null; do',
        "SESSION_ID=$(tmux display-message -p -t \"$TMUX_PANE\" '#{session_id}')",
        'tmux display-message -p -t "${TMUX_PANE}" x',
        "tmux has-session -t '$3'",
        "tmux capture-pane -p -t '%12'",
        '# tmux has-session -t "$SESSION"',
    ],
)
def test_bare_tmux_target_rule_accepts_exact_names_and_tmux_ids(line: str) -> None:
    assert _BARE_TMUX_TARGET_PATTERN.search(line) is None


@pytest.mark.parametrize(
    "line",
    [
        "    import os",
        "    import os.path as osp",
        "    import json as _json, os as _os",
        "    import sys, os  # the shell needs both",
        "    import pdb; pdb.set_trace()",
        "\timport os",
        "    from pathlib import Path",
    ],
)
def test_inline_import_rule_flags_an_indented_import_statement(line: str) -> None:
    assert _INLINE_IMPORT_PATTERN.search(line) is not None


@pytest.mark.parametrize(
    "line",
    [
        "    import only reaches the log. A failure carries the reason.",
        "    import the cookies of the default profile",
        "import os",
        "from pathlib import Path",
    ],
)
def test_inline_import_rule_ignores_prose_and_top_level_imports(line: str) -> None:
    assert _INLINE_IMPORT_PATTERN.search(line) is None


def test_inline_import_rule_match_stops_at_the_end_of_the_import_line() -> None:
    source = "    import os\n\n    import sys\n"
    assert [match.group(0) for match in _INLINE_IMPORT_PATTERN.finditer(source)] == [
        "    import os",
        "    import sys",
    ]


@pytest.mark.parametrize(
    "line",
    [
        "import yaml",
        "settings = yaml.safe_load(text)",
        'CONFIG_PATH = ROOT / "config.yaml"',
        'OTHER_LOCK_PATH = ROOT / "my-lock.yaml"',
    ],
)
def test_yaml_usage_rule_flags_a_yaml_library_and_a_yaml_file_of_the_projects_own(line: str) -> None:
    assert _YAML_USAGE_PATTERN.search(line) is not None


@pytest.mark.parametrize(
    "line",
    [
        'LOCKFILE_PATH = APP_ROOT / "pnpm-lock.yaml"',
        "Bump the package.json dependency (and refresh pnpm-lock.yaml).",
    ],
)
def test_yaml_usage_rule_ignores_the_name_of_pnpms_lockfile(line: str) -> None:
    assert _YAML_USAGE_PATTERN.search(line) is None
