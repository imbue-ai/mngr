import io
import json
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr.hosts.background_tasks import SESSION_TITLE_RELATIVE_PATH
from imbue.mngr_grok.resources import grok_statusline
from imbue.mngr_grok.resources.testing import TEST_FIXTURES_DIR
from imbue.mngr_grok.resources.testing import read_complete_jsonl_records

_SCRIPT_PATH: Final[Path] = Path(grok_statusline.__file__)
_PAYLOADS_PATH: Final[Path] = TEST_FIXTURES_DIR / "statusline" / "payloads.jsonl"


def _load_payload(label: str) -> dict[str, Any]:
    return next(
        record["payload"] for record in read_complete_jsonl_records(_PAYLOADS_PATH) if record["label"] == label
    )


def _run_script(
    state_dir: Path, stdin_text: str, extra_environment: Mapping[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run the script as grok runs it, with the payload on stdin."""
    environment = {**os.environ, "MNGR_AGENT_STATE_DIR": str(state_dir), **extra_environment}
    return subprocess.run(
        [str(_SCRIPT_PATH)], input=stdin_text, env=environment, capture_output=True, text=True, timeout=10
    )


def _run_in_process(state_dir: Path, stdin_text: str) -> int:
    return grok_statusline.main(io.BytesIO(stdin_text.encode()), {"MNGR_AGENT_STATE_DIR": str(state_dir)}, ())


def _make_empty_dir(tmp_path: Path, name: str) -> Path:
    """An empty directory beside the test's HOME, which also lives in `tmp_path`."""
    directory = tmp_path / name
    directory.mkdir()
    return directory


def _read_model_state(state_dir: Path) -> dict[str, Any]:
    return json.loads((state_dir / grok_statusline.MODEL_STATE_FILENAME).read_text())


@pytest.mark.parametrize(
    ("label", "expected_state"),
    [
        ("at_session_start", {"model": "stub", "effort": "high", "fast": False}),
        ("during_first_turn", {"model": "stub", "effort": "high", "fast": False}),
        ("after_effort_low", {"model": "stub", "effort": "low", "fast": False}),
        ("after_model_without_efforts", {"model": "stub2", "effort": None, "fast": False}),
    ],
)
def test_build_model_state_reads_the_model_id_and_effort_level_grok_sent(
    label: str, expected_state: dict[str, Any]
) -> None:
    assert grok_statusline.build_model_state(_load_payload(label)) == expected_state


@pytest.mark.parametrize(
    "payload",
    [{}, {"model": "stub-model"}, {"model": {"display_name": "Stub"}}, {"model": {"id": ""}}, {"model": {"id": 7}}],
)
def test_build_model_state_is_none_without_a_model_id(payload: dict[str, Any]) -> None:
    assert grok_statusline.build_model_state(payload) is None


def test_build_model_state_writes_null_for_an_effort_without_a_level() -> None:
    payload = {"model": {"id": "grok-4.6"}, "effort": {"level": None}}

    assert grok_statusline.build_model_state(payload) == {"model": "grok-4.6", "effort": None, "fast": False}


@pytest.mark.parametrize(
    ("label", "expected_session_title"),
    [
        ("during_first_turn", "SLOWTEST hello statusline"),
        ("after_generated_title", "STUB_SIDE_REPLY k=5"),
        ("after_rename", "Fix login bug"),
    ],
)
def test_read_session_title_reads_the_session_name_grok_sent(label: str, expected_session_title: str) -> None:
    assert grok_statusline.read_session_title(_load_payload(label)) == expected_session_title


@pytest.mark.parametrize(
    "payload",
    [{}, {"session_name": ""}, {"session_name": " \t\n"}, {"session_name": None}, {"session_name": 7}],
)
def test_read_session_title_is_none_without_a_session_name(payload: dict[str, Any]) -> None:
    assert grok_statusline.read_session_title(payload) is None


def test_read_session_title_is_none_for_the_payload_before_the_first_prompt() -> None:
    assert grok_statusline.read_session_title(_load_payload("at_session_start")) is None


def test_read_session_title_keeps_the_session_name_exactly() -> None:
    session_name = '  Rename "auth" \\ 100% done  '

    assert grok_statusline.read_session_title({"session_name": session_name}) == session_name


def test_script_prints_nothing_and_writes_only_the_model_state_and_the_session_title(tmp_path: Path) -> None:
    state_dir = _make_empty_dir(tmp_path, "state")

    result = _run_script(state_dir, json.dumps(_load_payload("during_first_turn")) + "\n", {})

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert (state_dir / grok_statusline.MODEL_STATE_FILENAME).read_text() == (
        '{"model":"stub","effort":"high","fast":false}'
    )
    assert (state_dir / grok_statusline.SESSION_TITLE_RELATIVE_PATH).read_bytes() == b"SLOWTEST hello statusline"
    assert sorted(str(path.relative_to(state_dir)) for path in state_dir.rglob("*")) == [
        grok_statusline.MODEL_STATE_FILENAME,
        str(grok_statusline.SESSION_TITLE_RELATIVE_PATH.parent),
        str(grok_statusline.SESSION_TITLE_RELATIVE_PATH),
    ]


def test_the_session_title_file_is_the_one_mngr_reads() -> None:
    assert grok_statusline.SESSION_TITLE_RELATIVE_PATH == Path(SESSION_TITLE_RELATIVE_PATH)


def test_script_writes_a_non_ascii_session_title_as_utf_8(tmp_path: Path) -> None:
    result = _run_script(tmp_path, json.dumps({"session_name": "修复登录问题 – café"}), {})

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert (tmp_path / grok_statusline.SESSION_TITLE_RELATIVE_PATH).read_bytes() == "修复登录问题 – café".encode()


def test_an_unchanged_session_title_is_not_rewritten_and_a_rename_rewrites_it(tmp_path: Path) -> None:
    session_title_path = tmp_path / grok_statusline.SESSION_TITLE_RELATIVE_PATH
    _run_in_process(tmp_path, json.dumps(_load_payload("after_generated_title")))
    first_stat = session_title_path.stat()

    _run_in_process(tmp_path, json.dumps(_load_payload("after_generated_title")))
    unchanged_stat = session_title_path.stat()
    _run_in_process(tmp_path, json.dumps(_load_payload("after_rename")))
    renamed_stat = session_title_path.stat()

    assert (unchanged_stat.st_ino, unchanged_stat.st_mtime_ns) == (first_stat.st_ino, first_stat.st_mtime_ns)
    assert renamed_stat.st_ino != first_stat.st_ino
    assert session_title_path.read_text() == "Fix login bug"
    assert [path.name for path in session_title_path.parent.iterdir()] == [session_title_path.name]


@pytest.mark.skipif(os.geteuid() == 0, reason="root is not held to directory permissions")
def test_the_session_title_is_written_through_a_temporary_file_inside_the_status_dir(tmp_path: Path) -> None:
    state_dir = _make_empty_dir(tmp_path, "state")
    (state_dir / grok_statusline.SESSION_TITLE_RELATIVE_PATH.parent).mkdir()
    state_dir.chmod(0o555)
    try:
        exit_code = _run_in_process(state_dir, json.dumps({"session_name": "Fix login bug"}))
    finally:
        state_dir.chmod(0o755)

    assert exit_code == 0
    assert (state_dir / grok_statusline.SESSION_TITLE_RELATIVE_PATH).read_text() == "Fix login bug"


def test_a_failed_session_title_write_leaves_no_temporary_file(tmp_path: Path) -> None:
    state_dir = _make_empty_dir(tmp_path, "state")

    result = subprocess.run(
        ["sh", "-c", 'ulimit -f 0 && exec "$0"', str(_SCRIPT_PATH)],
        input=json.dumps({"session_name": "Fix login bug"}),
        env={**os.environ, "MNGR_AGENT_STATE_DIR": str(state_dir)},
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert list((state_dir / grok_statusline.SESSION_TITLE_RELATIVE_PATH.parent).iterdir()) == []


@pytest.mark.parametrize(
    "stdin_text",
    ["not json", "[1, 2]", '{"model": {"id": "stub"}}', '{"session_name": ""}', '{"session_name": null}'],
)
def test_a_payload_without_a_session_name_leaves_the_session_title_alone(tmp_path: Path, stdin_text: str) -> None:
    _run_in_process(tmp_path, json.dumps(_load_payload("after_rename")))

    result = _run_script(tmp_path, stdin_text, {})

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert (tmp_path / grok_statusline.SESSION_TITLE_RELATIVE_PATH).read_text() == "Fix login bug"


def test_an_unwritable_session_title_is_logged_and_the_model_state_is_still_written(tmp_path: Path) -> None:
    (tmp_path / grok_statusline.SESSION_TITLE_RELATIVE_PATH.parent).write_text("not a directory")

    result = _run_script(tmp_path, json.dumps(_load_payload("during_first_turn")), {})

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert _read_model_state(tmp_path) == {"model": "stub", "effort": "high", "fast": False}
    assert " error:" in (tmp_path / "logs" / "grok_statusline.log").read_text()


def test_a_session_title_utf_8_cannot_encode_is_logged_and_exits_zero(tmp_path: Path) -> None:
    exit_code = _run_in_process(tmp_path, '{"session_name": "\\ud800"}')

    log_lines = (tmp_path / "logs" / "grok_statusline.log").read_text().splitlines()
    assert exit_code == 0
    assert len(log_lines) == 1 and " error:UnicodeEncodeError: " in log_lines[0]
    assert not (tmp_path / grok_statusline.SESSION_TITLE_RELATIVE_PATH).exists()


def test_an_unchanged_model_state_is_not_rewritten_and_a_switch_rewrites_it(tmp_path: Path) -> None:
    model_state_path = tmp_path / grok_statusline.MODEL_STATE_FILENAME
    _run_in_process(tmp_path, json.dumps(_load_payload("at_session_start")))
    first_stat = model_state_path.stat()

    _run_in_process(tmp_path, json.dumps(_load_payload("during_first_turn")))
    unchanged_stat = model_state_path.stat()
    _run_in_process(tmp_path, json.dumps(_load_payload("after_effort_low")))
    switched_stat = model_state_path.stat()

    assert (unchanged_stat.st_ino, unchanged_stat.st_mtime_ns) == (first_stat.st_ino, first_stat.st_mtime_ns)
    assert switched_stat.st_ino != first_stat.st_ino
    assert _read_model_state(tmp_path) == {"model": "stub", "effort": "low", "fast": False}


@pytest.mark.parametrize("stdin_text", ["not json", "[1, 2]", '{"model": {"id": 7}}'])
def test_a_payload_without_a_model_leaves_the_model_state_alone(tmp_path: Path, stdin_text: str) -> None:
    _run_in_process(tmp_path, json.dumps(_load_payload("after_effort_low")))

    result = _run_script(tmp_path, stdin_text, {})

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert _read_model_state(tmp_path) == {"model": "stub", "effort": "low", "fast": False}


def test_a_malformed_payload_is_logged(tmp_path: Path) -> None:
    exit_code = _run_in_process(tmp_path, "not json")

    log_lines = (tmp_path / "logs" / "grok_statusline.log").read_text().splitlines()
    assert exit_code == 0
    assert len(log_lines) == 1 and " error:JSONDecodeError: " in log_lines[0]


def test_an_unwritable_model_state_is_logged_and_the_session_title_is_still_written(tmp_path: Path) -> None:
    (tmp_path / grok_statusline.MODEL_STATE_FILENAME).mkdir()

    result = _run_script(tmp_path, json.dumps(_load_payload("during_first_turn")), {})

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert " error:" in (tmp_path / "logs" / "grok_statusline.log").read_text()
    assert (tmp_path / grok_statusline.SESSION_TITLE_RELATIVE_PATH).read_text() == "SLOWTEST hello statusline"


def test_a_nested_grok_writes_nothing(tmp_path: Path) -> None:
    state_dir = _make_empty_dir(tmp_path, "state")

    result = _run_script(state_dir, json.dumps(_load_payload("during_first_turn")), {"GROK_AGENT": "1"})

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert list(state_dir.iterdir()) == []


def test_script_without_a_state_dir_writes_nothing(tmp_path: Path) -> None:
    work_dir = _make_empty_dir(tmp_path, "work")

    result = subprocess.run(
        [str(_SCRIPT_PATH)],
        input=json.dumps(_load_payload("during_first_turn")),
        env={key: value for key, value in os.environ.items() if key != "MNGR_AGENT_STATE_DIR"},
        cwd=work_dir,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert list(work_dir.iterdir()) == []


def test_script_is_an_executable_python3_script() -> None:
    assert _SCRIPT_PATH.read_text().startswith("#!/usr/bin/env python3\n")
    assert os.access(_SCRIPT_PATH, os.X_OK)
