from pathlib import Path

import pytest
from inline_snapshot import snapshot

from imbue.imbue_common.ratchet_testing import standard_ratchet_checks as rc
from imbue.imbue_common.ratchet_testing.ratchets import TEST_FILE_PATTERNS

_DIR = Path(__file__).parent.parent.parent

pytestmark = pytest.mark.ratchet_scan(_DIR)


# These files carry Python programs as strings that run inside a workspace container (or stand in
# for its tools in tests), which the regexes cannot tell from the file's own code: the programs'
# prints are their return protocol, and their processes, loops, and imports are the container's.
_EMBEDDED_CONTAINER_SCRIPTS: tuple[str, ...] = (
    "test_litellm_via_workspace.py",
    "*/desktop_client/update_program_stubs_testing.py",
    "*/desktop_client/backup_lease_stub_testing.py",
    "*/desktop_client/latchkey/mock_latchkey_binary_test.py",
    "*/smoke_tests/dwt_workspace_scripts.py",
    "*/smoke_tests/workspace_runner_scripts.py",
)

# The programs the app runs inside a workspace (see workspace_programs/README.md). They are
# standard-library only, so stdout/stderr are their only output channels (a marker-prefixed JSON
# line is how each answers the app) and they run the workspace's tools with subprocess directly.
_WORKSPACE_PROGRAMS: tuple[str, ...] = ("workspace_programs/*.py",)


# ratchet_group("Code safety")


def test_prevent_todos() -> None:
    rc.check_todos(_DIR, snapshot(0))


def test_prevent_exec() -> None:
    rc.check_exec(_DIR, snapshot(0))


def test_prevent_eval() -> None:
    rc.check_eval(_DIR, snapshot(0))


def test_prevent_while_true() -> None:
    rc.check_while_true(_DIR, snapshot(0), excluded_patterns=_EMBEDDED_CONTAINER_SCRIPTS)


def test_prevent_time_sleep() -> None:
    rc.check_time_sleep(_DIR, snapshot(11), excluded_patterns=_EMBEDDED_CONTAINER_SCRIPTS)


def test_prevent_global_keyword() -> None:
    rc.check_global_keyword(_DIR, snapshot(0))


def test_prevent_bare_print() -> None:
    rc.check_bare_print(_DIR, snapshot(5), excluded_patterns=_EMBEDDED_CONTAINER_SCRIPTS + _WORKSPACE_PROGRAMS)


# ratchet_group("Exception handling")


def test_prevent_bare_except() -> None:
    rc.check_bare_except(_DIR, snapshot(0))


def test_prevent_broad_exception_catch() -> None:
    rc.check_broad_exception_catch(_DIR, snapshot(10))


def test_prevent_base_exception_catch() -> None:
    rc.check_base_exception_catch(_DIR, snapshot(0))


def test_prevent_builtin_exception_raises() -> None:
    rc.check_builtin_exception_raises(_DIR, snapshot(0))


def test_prevent_silent_decode_error_catches() -> None:
    rc.check_silent_decode_error_catches(_DIR, snapshot(3))


# ratchet_group("Import style")


def test_prevent_inline_imports() -> None:
    rc.check_inline_imports(_DIR, snapshot(1), excluded_patterns=_EMBEDDED_CONTAINER_SCRIPTS)


def test_prevent_relative_imports() -> None:
    rc.check_relative_imports(_DIR, snapshot(0))


def test_prevent_import_datetime() -> None:
    rc.check_import_datetime(_DIR, snapshot(0))


def test_prevent_importlib_import_module() -> None:
    rc.check_importlib_import_module(_DIR, snapshot(0))


def test_prevent_getattr() -> None:
    rc.check_getattr(_DIR, snapshot(0))


def test_prevent_setattr() -> None:
    rc.check_setattr(_DIR, snapshot(0))


# ratchet_group("Banned libraries and patterns")


def test_prevent_asyncio_import() -> None:
    rc.check_asyncio_import(_DIR, snapshot(0))


def test_prevent_pandas_import() -> None:
    rc.check_pandas_import(_DIR, snapshot(0))


def test_prevent_dataclasses_import() -> None:
    rc.check_dataclasses_import(_DIR, snapshot(0))


def test_prevent_namedtuple() -> None:
    rc.check_namedtuple(_DIR, snapshot(0))


def test_prevent_yaml_usage() -> None:
    rc.check_yaml_usage(_DIR, snapshot(10))


def test_prevent_functools_partial() -> None:
    rc.check_functools_partial(_DIR, snapshot(0))


def test_prevent_exit_stack() -> None:
    rc.check_exit_stack(_DIR, snapshot(0))


def test_prevent_async_await() -> None:
    rc.check_async_await(_DIR, snapshot(0))


def test_prevent_httpx_import() -> None:
    rc.check_httpx_import(_DIR, snapshot(0))


# ratchet_group("Hardcoded paths")


def test_prevent_hardcoded_claude_dir() -> None:
    rc.check_hardcoded_claude_dir(_DIR, snapshot(0))


def test_prevent_hardcoded_guarded_binary() -> None:
    rc.check_hardcoded_guarded_binary(_DIR, snapshot(0))


# ratchet_group("Naming conventions")


def test_prevent_num_prefix() -> None:
    rc.check_num_prefix(_DIR, snapshot(1))


# ratchet_group("Documentation")


@pytest.mark.flaky
def test_prevent_trailing_comments() -> None:
    rc.check_trailing_comments(_DIR, snapshot(1))


def test_prevent_init_docstrings() -> None:
    rc.check_init_docstrings(_DIR, snapshot(0))


@pytest.mark.timeout(10)
def test_prevent_args_in_docstrings() -> None:
    rc.check_args_in_docstrings(_DIR, snapshot(0))


@pytest.mark.timeout(10)
def test_prevent_returns_in_docstrings() -> None:
    rc.check_returns_in_docstrings(_DIR, snapshot(0))


# ratchet_group("Type safety")


def test_prevent_literal_with_multiple_options() -> None:
    rc.check_literal_with_multiple_options(_DIR, snapshot(0))


def test_prevent_bare_generic_types() -> None:
    rc.check_bare_generic_types(_DIR, snapshot(0))


def test_prevent_typing_builtin_imports() -> None:
    rc.check_typing_builtin_imports(_DIR, snapshot(0))


def test_prevent_short_uuid_ids() -> None:
    rc.check_short_uuid_ids(_DIR, snapshot(0))


# ratchet_group("Pydantic / models")


def test_prevent_model_copy() -> None:
    rc.check_model_copy(_DIR, snapshot(0))


# ratchet_group("Logging")


def test_prevent_fstring_logging() -> None:
    rc.check_fstring_logging(_DIR, snapshot(0))


def test_prevent_click_echo() -> None:
    rc.check_click_echo(_DIR, snapshot(0))


def test_prevent_logger_exception() -> None:
    rc.check_logger_exception(_DIR, snapshot(0))


# ratchet_group("Testing conventions")


def test_prevent_unittest_mock_imports() -> None:
    rc.check_unittest_mock_imports(_DIR, snapshot(0))


def test_prevent_monkeypatch_setattr() -> None:
    rc.check_monkeypatch_setattr(_DIR, snapshot(0))


def test_prevent_test_container_classes() -> None:
    rc.check_test_container_classes(_DIR, snapshot(0))


def test_prevent_pytest_mark_integration() -> None:
    rc.check_pytest_mark_integration(_DIR, snapshot(0))


# ratchet_group("Process management")


def test_prevent_raw_start_new_thread() -> None:
    rc.check_raw_start_new_thread(_DIR, snapshot(41))


def test_prevent_os_fork() -> None:
    rc.check_os_fork(_DIR, snapshot(0))


def test_prevent_bare_urwid_tty_signal_keys() -> None:
    rc.check_bare_urwid_tty_signal_keys(_DIR, snapshot(0))


def test_prevent_direct_subprocess() -> None:
    excluded = TEST_FILE_PATTERNS + (
        "testing.py",
        "scripts/*.py",
        "hatch_build.py",
        "*/latchkey/_spawn.py",
        "*/desktop_client/forward_cli.py",
        "*/desktop_client/destroying.py",
        "*/deployment_tests/helpers.py",
        "*/desktop_client/e2e_workspace_runner.py",
        "*/desktop_client/default_workspace_template_worktree.py",
        *_EMBEDDED_CONTAINER_SCRIPTS,
        *_WORKSPACE_PROGRAMS,
    )
    rc.check_direct_subprocess(_DIR, snapshot(0), excluded_patterns=excluded)


def test_prevent_bare_tmux_targets() -> None:
    rc.check_bare_tmux_targets(_DIR, snapshot(0))


def test_prevent_raw_concurrency_group_executor() -> None:
    rc.check_raw_concurrency_group_executor(_DIR, snapshot(2))


# ratchet_group("Modal images")


def test_prevent_unpinned_modal_pip_install() -> None:
    rc.check_unpinned_modal_pip_install(_DIR, snapshot(0))


# ratchet_group("AST-based ratchets")


def test_prevent_if_elif_without_else() -> None:
    rc.check_if_elif_without_else(_DIR, snapshot(2))


def test_prevent_inline_functions() -> None:
    rc.check_inline_functions(_DIR, snapshot(6))


def test_prevent_underscore_imports() -> None:
    rc.check_underscore_imports(_DIR, snapshot(0))


def test_prevent_init_methods_in_non_exception_classes() -> None:
    rc.check_init_methods_in_non_exception_classes(_DIR, snapshot(1))


def test_prevent_cast_usage() -> None:
    rc.check_cast_usage(_DIR, snapshot(0))


def test_prevent_assert_isinstance() -> None:
    rc.check_assert_isinstance(_DIR, snapshot(0))


def test_prevent_per_file_host_upload() -> None:
    rc.check_per_file_host_upload(_DIR, snapshot(0))


# ratchet_group("Project-level checks")


def test_prevent_code_in_init_files() -> None:
    rc.check_code_in_init_files(_DIR, snapshot(0))
