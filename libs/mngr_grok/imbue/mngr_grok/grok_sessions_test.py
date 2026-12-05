import json
import re
import stat
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Final

import pytest
from inline_snapshot import snapshot

from imbue.mngr.api.providers import get_local_host
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import UserInputError
from imbue.mngr.hosts.host import Host
from imbue.mngr.interfaces.data_types import FileType
from imbue.mngr.interfaces.host import HostLocation
from imbue.mngr.primitives import AgentId
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_grok.grok_config import SESSION_ID_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import GROK_SESSIONS_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import GrokSessionError
from imbue.mngr_grok.grok_sessions import GrokSessionSource
from imbue.mngr_grok.grok_sessions import ROOTS_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import SESSION_META_FILENAME
from imbue.mngr_grok.grok_sessions import SESSION_WORKSPACE_PATHS_KEY
from imbue.mngr_grok.grok_sessions import build_grok_preserved_items
from imbue.mngr_grok.grok_sessions import copy_adopted_grok_session
from imbue.mngr_grok.grok_sessions import copy_cloned_grok_session
from imbue.mngr_grok.grok_sessions import find_local_session_dir
from imbue.mngr_grok.grok_sessions import find_resumable_session_dir
from imbue.mngr_grok.grok_sessions import get_local_user_grok_home
from imbue.mngr_grok.grok_sessions import is_valid_grok_session_id
from imbue.mngr_grok.grok_sessions import list_local_root_session_dirs
from imbue.mngr_grok.grok_sessions import read_recorded_grok_session_id
from imbue.mngr_grok.grok_sessions import rebind_session_meta
from imbue.mngr_grok.grok_sessions import record_grok_session_to_resume
from imbue.mngr_grok.grok_sessions import resolve_canonical_work_dir
from imbue.mngr_grok.grok_sessions import resolve_grok_adopt_session
from imbue.mngr_grok.testing import SESSION_SOURCE_WORK_DIR
from imbue.mngr_grok.testing import SESSION_STORE_BYTES
from imbue.mngr_grok.testing import SESSION_STORE_FILENAME
from imbue.mngr_grok.testing import USER_SESSIONS_RELATIVE_PATH
from imbue.mngr_grok.testing import make_grok_session_dir

# The meta.json grok 2.0.9 wrote for a root session and for a fork's subagent child, the work dir shortened.
_ROOT_META_TEXT: Final[str] = (
    '{"schemaVersion":1,"sessionId":"f03c0de4-7851-4937-9be1-498f81ebf172","origin":"host-native",'
    '"createdAtMs":1796375510886,"updatedAtMs":1796375544709,'
    '"title":"Remember this exact secret for later: SECRET-alpha1x. Reply with just","isArchived":false,'
    '"workspacePaths":["/private/tmp/source/work"],'
    '"latestRootBlobIdHex":"201b862d875a38657a4e465483cd2b9d1a9ca11faf34ec51238d284145fcf8b3"}'
)
_FORK_CHILD_META_TEXT: Final[str] = (
    '{"schemaVersion":1,"sessionId":"b57f950e-2092-4862-8d0d-57a39473f6c1","origin":"migrated-from-renderer-cas",'
    '"createdAtMs":1796364349874,"updatedAtMs":1796364349924,"isArchived":false,'
    '"latestRootBlobIdHex":"51a943b484688a75a6001c52dbfe437ef99cd25d04a5940ccf16e981f566e412"}'
)


def _read_workspace_paths(session_dir: Path) -> list[str]:
    return json.loads((session_dir / SESSION_META_FILENAME).read_text())[SESSION_WORKSPACE_PATHS_KEY]


def test_preserved_items_cover_transcripts_sessions_and_session_pointers() -> None:
    items = build_grok_preserved_items(is_memory_enabled=False)

    assert [(item.rel_path, item.kind) for item in items] == [
        ("logs/grok_transcript", FileType.DIRECTORY),
        ("events/grok/common_transcript", FileType.DIRECTORY),
        ("plugin/grok/home/agent-host/sessions", FileType.DIRECTORY),
        ("plugin/grok/home/agent-host/projects", FileType.DIRECTORY),
        ("plugin/grok/session_id", FileType.FILE),
        ("plugin/grok/roots", FileType.FILE),
    ]


def test_preserved_items_add_the_memory_store_when_memory_is_on() -> None:
    items = build_grok_preserved_items(is_memory_enabled=True)

    assert items[-1].rel_path == "plugin/grok/home/memory-v2"
    assert items[-1].kind == FileType.DIRECTORY
    assert len(items) == len(build_grok_preserved_items(is_memory_enabled=False)) + 1


@pytest.mark.parametrize(
    ("candidate", "is_valid"),
    [
        ("01a156d6-f927-7091-91a4-f6692a5800da", True),
        ("session.v2_x", True),
        ("", False),
        ("../escape", False),
        ("a/b", False),
        (".hidden", False),
        ("a" * 129, False),
    ],
)
def test_is_valid_grok_session_id(candidate: str, is_valid: bool) -> None:
    assert is_valid_grok_session_id(candidate) is is_valid


def test_find_resumable_session_dir_skips_a_directory_without_its_meta_file(local_host: Host, tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    resumable_id = str(uuid.uuid4())
    unresumable_id = str(uuid.uuid4())
    resumable_dir = make_grok_session_dir(sessions_dir, resumable_id)
    make_grok_session_dir(sessions_dir, unresumable_id, is_resumable=False)

    assert find_resumable_session_dir(local_host, sessions_dir, resumable_id) == resumable_dir
    assert find_resumable_session_dir(local_host, sessions_dir, unresumable_id) is None
    assert find_resumable_session_dir(local_host, tmp_path / "missing", resumable_id) is None


@pytest.mark.parametrize(("content", "expected"), [(None, None), ("", None), ("  \n", None), ("sid-1\n", "sid-1")])
def test_read_recorded_grok_session_id(
    local_host: Host, tmp_path: Path, content: str | None, expected: str | None
) -> None:
    if content is not None:
        session_id_path = tmp_path / SESSION_ID_RELATIVE_PATH
        session_id_path.parent.mkdir(parents=True)
        session_id_path.write_text(content)

    assert read_recorded_grok_session_id(local_host, tmp_path) == expected


def test_resolve_canonical_work_dir_follows_symlinks(local_host: Host, tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real_dir)

    assert resolve_canonical_work_dir(local_host, link) == str(real_dir.resolve())


def test_resolve_canonical_work_dir_raises_for_a_missing_dir(local_host: Host, tmp_path: Path) -> None:
    with pytest.raises(GrokSessionError, match="canonical path"):
        resolve_canonical_work_dir(local_host, tmp_path / "missing")


def test_rebind_session_meta_replaces_only_the_folders_of_a_captured_root_meta() -> None:
    rebound_meta_text = rebind_session_meta(_ROOT_META_TEXT, "/new/work dir", "meta.json")

    assert rebound_meta_text == snapshot(
        '{"schemaVersion":1,"sessionId":"f03c0de4-7851-4937-9be1-498f81ebf172","origin":"host-native","createdAtMs":1796375510886,"updatedAtMs":1796375544709,"title":"Remember this exact secret for later: SECRET-alpha1x. Reply with just","isArchived":false,"workspacePaths":["/new/work dir"],"latestRootBlobIdHex":"201b862d875a38657a4e465483cd2b9d1a9ca11faf34ec51238d284145fcf8b3"}'
    )


def test_rebind_session_meta_names_the_folder_in_a_meta_that_lists_none() -> None:
    rebound_meta = json.loads(rebind_session_meta(_FORK_CHILD_META_TEXT, "/new/work", "meta.json"))

    assert rebound_meta == {**json.loads(_FORK_CHILD_META_TEXT), "workspacePaths": ["/new/work"]}


@pytest.mark.parametrize(
    ("meta_text", "expected_message"),
    [
        ('{"schemaVersion":1,', "sessions/sid/meta.json is not valid JSON"),
        ("", "sessions/sid/meta.json is not valid JSON"),
        ('["/work"]', "sessions/sid/meta.json is not a JSON object"),
    ],
)
def test_rebind_session_meta_rejects_text_that_is_not_a_json_object(meta_text: str, expected_message: str) -> None:
    with pytest.raises(GrokSessionError, match=expected_message):
        rebind_session_meta(meta_text, "/new/work", "sessions/sid/meta.json")


@pytest.mark.rsync
def test_copy_cloned_grok_session_copies_the_recorded_session_bound_to_the_new_work_dir(
    local_host: Host, tmp_path: Path
) -> None:
    source_state_dir = tmp_path / "source"
    session_id = str(uuid.uuid4())
    source_session_dir = make_grok_session_dir(source_state_dir / GROK_SESSIONS_RELATIVE_PATH, session_id)
    (source_state_dir / SESSION_ID_RELATIVE_PATH).write_text(session_id + "\n")
    make_grok_session_dir(source_state_dir / GROK_SESSIONS_RELATIVE_PATH, str(uuid.uuid4()))
    dest_state_dir = tmp_path / "dest"

    copied_id = copy_cloned_grok_session(
        local_host, dest_state_dir, "/new/work", HostLocation(host=local_host, path=source_state_dir)
    )

    assert copied_id == session_id
    dest_sessions_dir = dest_state_dir / GROK_SESSIONS_RELATIVE_PATH
    assert sorted(path.name for path in dest_sessions_dir.iterdir()) == [session_id]
    dest_session_dir = dest_sessions_dir / session_id
    assert (dest_session_dir / SESSION_STORE_FILENAME).read_bytes() == SESSION_STORE_BYTES
    source_meta = json.loads((source_session_dir / SESSION_META_FILENAME).read_text())
    assert source_meta[SESSION_WORKSPACE_PATHS_KEY] == [SESSION_SOURCE_WORK_DIR]
    assert json.loads((dest_session_dir / SESSION_META_FILENAME).read_text()) == {
        **source_meta,
        SESSION_WORKSPACE_PATHS_KEY: ["/new/work"],
    }
    assert stat.S_IMODE((dest_session_dir / SESSION_META_FILENAME).stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("recorded_session_id", "expected_warning"),
    [
        (None, "records no grok session to resume"),
        ("unresumable", "has no resumable copy of grok session unresumable"),
        ("../escaped", "records '../escaped', which is not a grok session id"),
    ],
)
def test_copy_cloned_grok_session_returns_none_without_a_resumable_session(
    local_host: Host, tmp_path: Path, recorded_session_id: str | None, expected_warning: str
) -> None:
    source_state_dir = tmp_path / "source"
    sessions_dir = source_state_dir / GROK_SESSIONS_RELATIVE_PATH
    make_grok_session_dir(sessions_dir, "unresumable", is_resumable=False)
    make_grok_session_dir(sessions_dir.parent, "escaped")
    if recorded_session_id is not None:
        (source_state_dir / SESSION_ID_RELATIVE_PATH).write_text(recorded_session_id + "\n")
    dest_state_dir = tmp_path / "dest"

    source_location = HostLocation(host=local_host, path=source_state_dir)
    with capture_loguru() as log_output:
        copied_id = copy_cloned_grok_session(local_host, dest_state_dir, "/w", source_location)

    assert copied_id is None
    assert expected_warning in log_output.getvalue()
    assert not dest_state_dir.exists()


@pytest.mark.rsync
def test_copy_adopted_grok_session_copies_from_the_local_machine_bound_to_the_new_work_dir(
    local_host: Host, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    session_id = str(uuid.uuid4())
    source_dir = make_grok_session_dir(tmp_path / "user-sessions", session_id)

    copied_id = copy_adopted_grok_session(
        local_host,
        get_local_host(temp_mngr_ctx),
        tmp_path / "dest",
        "/w",
        GrokSessionSource(session_id=session_id, session_dir=source_dir),
    )

    assert copied_id == session_id
    dest_session_dir = tmp_path / "dest" / GROK_SESSIONS_RELATIVE_PATH / session_id
    assert (dest_session_dir / SESSION_STORE_FILENAME).read_bytes() == SESSION_STORE_BYTES
    assert _read_workspace_paths(dest_session_dir) == ["/w"]
    assert _read_workspace_paths(source_dir) == [SESSION_SOURCE_WORK_DIR]


@pytest.mark.rsync
def test_copying_a_session_whose_meta_file_is_not_json_raises(
    local_host: Host, temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    session_id = str(uuid.uuid4())
    source_dir = make_grok_session_dir(tmp_path / "user-sessions", session_id)
    (source_dir / SESSION_META_FILENAME).write_text("not json")

    with pytest.raises(GrokSessionError, match=rf"{session_id}/meta.json is not valid JSON"):
        copy_adopted_grok_session(
            local_host,
            get_local_host(temp_mngr_ctx),
            tmp_path / "dest",
            "/w",
            GrokSessionSource(session_id=session_id, session_dir=source_dir),
        )


def test_record_grok_session_to_resume_writes_the_session_id_the_launch_reads(
    local_host: Host, tmp_path: Path
) -> None:
    (tmp_path / SESSION_ID_RELATIVE_PATH).parent.mkdir(parents=True)
    (tmp_path / SESSION_ID_RELATIVE_PATH).write_text("the-agent-s-own-id\n")

    record_grok_session_to_resume(local_host, tmp_path, "sid-7")

    assert (tmp_path / SESSION_ID_RELATIVE_PATH).read_text() == "sid-7\n"


_ROOT_ID: Final[str] = "01a156e0-c018-7ea0-8286-09c3b145c63a"
_SECOND_ROOT_ID: Final[str] = "01a156e0-c018-7ea0-8286-09c3b145c63b"
_CHILD_ID: Final[str] = "01a156e0-c018-7ea0-8286-09c3b145c63c"


def _make_agent_state_dir(tmp_path: Path, roots: Sequence[str]) -> Path:
    agent_state_dir = tmp_path / "agents" / "agent-1"
    (agent_state_dir / ROOTS_RELATIVE_PATH).parent.mkdir(parents=True)
    (agent_state_dir / ROOTS_RELATIVE_PATH).write_text("".join(f"{session_id}\n" for session_id in roots))
    return agent_state_dir


def test_list_local_root_session_dirs_follows_roots_in_order_and_leaves_out_child_sessions(tmp_path: Path) -> None:
    agent_state_dir = _make_agent_state_dir(tmp_path, [_SECOND_ROOT_ID, _ROOT_ID])
    sessions_dir = agent_state_dir / GROK_SESSIONS_RELATIVE_PATH
    first_root_dir = make_grok_session_dir(sessions_dir, _ROOT_ID)
    child_dir = make_grok_session_dir(sessions_dir, _CHILD_ID)
    second_root_dir = make_grok_session_dir(sessions_dir, _SECOND_ROOT_ID)

    assert list_local_root_session_dirs(agent_state_dir) == [second_root_dir, first_root_dir]
    assert find_local_session_dir(agent_state_dir, _CHILD_ID) == child_dir
    assert find_local_session_dir(agent_state_dir, _ROOT_ID) == first_root_dir
    assert first_root_dir == agent_state_dir / "plugin/grok/home/agent-host/sessions" / _ROOT_ID


def test_list_local_root_session_dirs_skips_repeats_and_roots_without_a_directory(tmp_path: Path) -> None:
    agent_state_dir = _make_agent_state_dir(tmp_path, [_SECOND_ROOT_ID, "never-written", _ROOT_ID, _SECOND_ROOT_ID])
    sessions_dir = agent_state_dir / GROK_SESSIONS_RELATIVE_PATH
    second_root_dir = make_grok_session_dir(sessions_dir, _SECOND_ROOT_ID)
    first_root_dir = make_grok_session_dir(sessions_dir, _ROOT_ID, is_resumable=False)

    assert list_local_root_session_dirs(agent_state_dir) == [second_root_dir, first_root_dir]


def test_list_local_root_session_dirs_is_empty_before_a_root_session_starts(tmp_path: Path) -> None:
    assert list_local_root_session_dirs(tmp_path / "agent") == []


@pytest.mark.parametrize("session_id", ["missing-session", "../agent-2", "*", ""])
def test_find_local_session_dir_is_none_for_an_absent_or_unsafe_session_id(tmp_path: Path, session_id: str) -> None:
    agent_state_dir = _make_agent_state_dir(tmp_path, [_ROOT_ID])
    make_grok_session_dir(agent_state_dir / GROK_SESSIONS_RELATIVE_PATH, _ROOT_ID)

    assert find_local_session_dir(agent_state_dir, session_id) is None


def test_get_local_user_grok_home_defaults_to_dot_grok(tmp_path: Path) -> None:
    assert get_local_user_grok_home() == tmp_path / ".grok"


def test_get_local_user_grok_home_honours_grok_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "custom"))

    assert get_local_user_grok_home() == tmp_path / "custom"


def test_get_local_user_grok_home_ignores_grok_home_inside_a_grok_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "parent-agent-home"))
    monkeypatch.setenv("GROK_AGENT", "1")

    assert get_local_user_grok_home() == tmp_path / ".grok"


def test_resolve_grok_adopt_session_finds_an_id_in_the_user_store(temp_mngr_ctx: MngrContext, tmp_path: Path) -> None:
    session_id = str(uuid.uuid4())
    session_dir = make_grok_session_dir(tmp_path / USER_SESSIONS_RELATIVE_PATH, session_id)

    source = resolve_grok_adopt_session(session_id, temp_mngr_ctx, tmp_path / ".grok")

    assert source == GrokSessionSource(session_id=session_id, session_dir=session_dir)


@pytest.mark.parametrize("agents_root_name", ["agents", "preserved"])
def test_resolve_grok_adopt_session_finds_an_id_in_a_live_or_preserved_agent_store(
    temp_mngr_ctx: MngrContext, temp_host_dir: Path, tmp_path: Path, agents_root_name: str
) -> None:
    session_id = str(uuid.uuid4())
    agent_sessions_dir = temp_host_dir / agents_root_name / str(AgentId.generate()) / GROK_SESSIONS_RELATIVE_PATH
    session_dir = make_grok_session_dir(agent_sessions_dir, session_id)

    source = resolve_grok_adopt_session(session_id, temp_mngr_ctx, tmp_path / ".grok")

    assert source.session_dir == session_dir


def test_resolve_grok_adopt_session_rejects_an_id_found_twice(
    temp_mngr_ctx: MngrContext, temp_host_dir: Path, tmp_path: Path
) -> None:
    session_id = str(uuid.uuid4())
    user_session_dir = make_grok_session_dir(tmp_path / USER_SESSIONS_RELATIVE_PATH, session_id)
    agent_sessions_dir = temp_host_dir / "agents" / str(AgentId.generate()) / GROK_SESSIONS_RELATIVE_PATH
    agent_session_dir = make_grok_session_dir(agent_sessions_dir, session_id)

    with pytest.raises(UserInputError, match="more than one place") as error:
        resolve_grok_adopt_session(session_id, temp_mngr_ctx, tmp_path / ".grok")

    assert str(user_session_dir) in str(error.value)
    assert str(agent_session_dir) in str(error.value)


@pytest.mark.parametrize("is_staged_without_meta", [False, True], ids=["no_directory", "directory_without_meta"])
def test_resolve_grok_adopt_session_rejects_an_id_without_a_resumable_directory(
    temp_mngr_ctx: MngrContext, tmp_path: Path, is_staged_without_meta: bool
) -> None:
    session_id = str(uuid.uuid4())
    make_grok_session_dir(tmp_path / USER_SESSIONS_RELATIVE_PATH, str(uuid.uuid4()))
    if is_staged_without_meta:
        make_grok_session_dir(tmp_path / USER_SESSIONS_RELATIVE_PATH, session_id, is_resumable=False)

    searched_store = re.escape(str(tmp_path / USER_SESSIONS_RELATIVE_PATH))
    with pytest.raises(UserInputError, match=rf"not found.*Searched {searched_store} and"):
        resolve_grok_adopt_session(session_id, temp_mngr_ctx, tmp_path / ".grok")


def test_resolve_grok_adopt_session_accepts_an_absolute_session_dir(
    temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    session_id = str(uuid.uuid4())
    session_dir = make_grok_session_dir(tmp_path / "elsewhere", session_id)

    source = resolve_grok_adopt_session(str(session_dir), temp_mngr_ctx, tmp_path / ".grok")

    assert source == GrokSessionSource(session_id=session_id, session_dir=session_dir.resolve())


@pytest.mark.parametrize(
    ("session_dir_name", "is_resumable"),
    [
        pytest.param(str(uuid.uuid4()), False, id="without_meta"),
        pytest.param(".hidden", True, id="not_a_session_id"),
    ],
)
def test_resolve_grok_adopt_session_rejects_an_absolute_dir_that_is_not_a_resumable_session(
    temp_mngr_ctx: MngrContext, tmp_path: Path, session_dir_name: str, is_resumable: bool
) -> None:
    session_dir = make_grok_session_dir(tmp_path / "elsewhere", session_dir_name, is_resumable=is_resumable)

    with pytest.raises(UserInputError, match="not a resumable grok session"):
        resolve_grok_adopt_session(str(session_dir), temp_mngr_ctx, tmp_path / ".grok")


def test_resolve_grok_adopt_session_rejects_an_id_that_is_not_a_file_name(
    temp_mngr_ctx: MngrContext, tmp_path: Path
) -> None:
    with pytest.raises(UserInputError, match="not a grok session id"):
        resolve_grok_adopt_session("../x", temp_mngr_ctx, tmp_path / ".grok")
