import importlib.resources
import io
import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import Final

from imbue.mngr import resources as mngr_resources
from imbue.mngr_grok.grok_sessions import GROK_PROJECTS_RELATIVE_PATH
from imbue.mngr_grok.grok_sessions import GROK_SESSIONS_RELATIVE_PATH
from imbue.mngr_grok.plugin import COMMON_TRANSCRIPT_SCRIPT_NAMES
from imbue.mngr_grok.plugin import RAW_TRANSCRIPT_SCRIPT_NAMES
from imbue.mngr_grok.resources import grok_hook
from imbue.mngr_grok.resources import grok_transcript_streamer

_RESOURCES_DIR: Final[Path] = Path(__file__).parent
_COMMON_TRANSCRIPT_LOCK_LIBRARY_NAME: Final[str] = "mngr_common_transcript_lib.sh"
_MNGR_LOG_LIBRARY_NAME: Final[str] = "mngr_log.sh"

TEST_FIXTURES_DIR: Final[Path] = _RESOURCES_DIR / "test_fixtures"
SESSION_FIXTURES_DIR: Final[Path] = TEST_FIXTURES_DIR / "sessions"
HOOK_FIXTURES_DIR: Final[Path] = TEST_FIXTURES_DIR / "hooks"
CONFIG_FIXTURES_DIR: Final[Path] = TEST_FIXTURES_DIR / "config"
SESSION_FIXTURE_NAMES: Final[tuple[str, ...]] = tuple(
    sorted(path.stem for path in SESSION_FIXTURES_DIR.glob("*.jsonl"))
)
# The sessions fixtures in which grok writes a message's line as its tool starts and again, with the message's text,
# as the tool ends: a pass that reads the first one streams both.
REWRITTEN_LINE_SESSION_FIXTURE_NAMES: Final[tuple[str, ...]] = ("narrated_tools", "refused_tools")
# Every sessions fixture but those and the one whose first line only an early pass sees, with the pass strides to
# compare.
SESSION_FIXTURES_AND_PASS_STRIDES: Final[tuple[tuple[str, int | None], ...]] = tuple(
    (scenario, pass_stride)
    for scenario in SESSION_FIXTURE_NAMES
    if scenario not in ("cancel_before_reply", *REWRITTEN_LINE_SESSION_FIXTURE_NAMES)
    for pass_stride in (2, 5, None)
)
TRANSCRIPT_SCRIPT_NAMES: Final[tuple[str, ...]] = RAW_TRANSCRIPT_SCRIPT_NAMES + COMMON_TRANSCRIPT_SCRIPT_NAMES
RAW_TRANSCRIPT_RELATIVE_PATH: Final[Path] = Path("logs", "grok_transcript", "events.jsonl")
_COMMON_TRANSCRIPT_RELATIVE_PATH: Final[Path] = Path("events", "grok", "common_transcript", "events.jsonl")
_LAUNCH_LOG_RELATIVE_PATH: Final[Path] = Path("events", "logs", "grok_launch", "events.jsonl")
_AGENT_SCRIPT_TIMEOUT_SECONDS: Final[float] = 60.0
# What the pinned grok puts in the `<user_query>` block of the user line it writes for its follow-up turn after a
# background subagent ends.
BACKGROUND_SUBAGENT_FOLLOW_UP_TEXT: Final[str] = (
    "Perform any necessary follow-up actions in response to the subagent completion above. If no follow-up work is"
    " needed, no further action is required. If you mention an agent or subagent in your response, link it with the"
    " `[Name](id)` Don't use generic label such as `[agent]`, `[worker]`, or `[subagent]`. For cloud subagents, when"
    " the agent has edited code, link to `[Review](bc-id#changes)`, or, if you know the exact added and deleted line"
    " counts, `[Review +A -D](bc-id#changes)`, replacing A and D with those counts. Never write A or D literally. Use"
    " `[Try Live](bc-id#desktop)` only when the agent used computer use. Don't repeat the same confirmation every"
    " time."
)
_NOT_ALPHANUMERIC_RUN: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9]+")


def install_transcript_scripts(state_dir: Path, script_names: Sequence[str], mngr_log_sh: str | None = None) -> None:
    """Copy mngr's common-transcript lock library and the named grok scripts into ``state_dir/commands/``.

    ``mngr_log_sh``, when given, is written as the ``commands/mngr_log.sh`` the scripts source.
    """
    commands_dir = state_dir / "commands"
    commands_dir.mkdir(parents=True, exist_ok=True)
    lock_library = importlib.resources.files(mngr_resources).joinpath(_COMMON_TRANSCRIPT_LOCK_LIBRARY_NAME)
    (commands_dir / _COMMON_TRANSCRIPT_LOCK_LIBRARY_NAME).write_text(lock_library.read_text())
    for script_name in script_names:
        shutil.copy(_RESOURCES_DIR / script_name, commands_dir / script_name)
    if mngr_log_sh is not None:
        (commands_dir / _MNGR_LOG_LIBRARY_NAME).write_text(mngr_log_sh)


def run_agent_command_script(
    state_dir: Path, script_name: str, *arguments: str, extra_env: Mapping[str, str] | None = None
) -> None:
    """Run ``state_dir/commands/<script_name>`` under bash for that agent state dir; it must succeed and print nothing."""
    result = subprocess.run(
        ["bash", str(state_dir / "commands" / script_name), *arguments],
        env={**os.environ, "MNGR_AGENT_STATE_DIR": str(state_dir), **(extra_env or {})},
        capture_output=True,
        text=True,
        timeout=_AGENT_SCRIPT_TIMEOUT_SECONDS,
    )
    outcome = (result.returncode, result.stdout, result.stderr)
    assert outcome == (0, "", ""), outcome


def read_session_fixture(scenario: str) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """A captured scenario's labels by session and prompt id, and its steps in the order observed."""
    records = read_complete_jsonl_records(SESSION_FIXTURES_DIR / f"{scenario}.jsonl")
    header = records[0]
    assert (header["kind"], header["binary"], header["capture"]) == ("labels", "grok 2.0.13", scenario)
    return {**header["sessions"], **header["prompts"]}, records[1:]


def find_fixture_id(scenario: str, label: str) -> str:
    """The session or prompt id a captured scenario labels `label`, e.g. `R`, `C1` or `p2`."""
    label_by_id, _ = read_session_fixture(scenario)
    return next(labelled_id for labelled_id, id_label in label_by_id.items() if id_label == label)


def write_file_as_grok(path: Path, text: str) -> None:
    """Replace `path` with a new file holding `text`, the way grok rewrites its transcripts and usage files."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(path.name + ".tmp")
    temporary_path.write_text(text)
    os.replace(temporary_path, path)


def find_fixture_transcript_path(state_dir: Path, scenario: str, relative_path: str) -> Path:
    """Where a replayed scenario's transcript file goes, given its path under grok's `agent-transcripts`."""
    project_name = _NOT_ALPHANUMERIC_RUN.sub("-", f"/scratch/{scenario}/work").strip("-")
    return state_dir / GROK_PROJECTS_RELATIVE_PATH / project_name / "agent-transcripts" / relative_path


def apply_session_fixture_step(state_dir: Path, scenario: str, step: Mapping[str, Any]) -> None:
    """Do one captured step: grok writing a transcript, its usage file or a run marker, or running mngr's hook."""
    sessions_dir = state_dir / GROK_SESSIONS_RELATIVE_PATH
    if step["kind"] == "transcript":
        write_file_as_grok(find_fixture_transcript_path(state_dir, scenario, step["path"]), step["content"])
    elif step["kind"] == "usage":
        write_file_as_grok(sessions_dir / step["sessionId"] / "usage.json", json.dumps(step["content"]))
    elif step["kind"] == "run_marker" and step["promptId"] is None:
        (sessions_dir / step["sessionId"] / "grok-started-run").unlink()
    elif step["kind"] == "run_marker":
        write_file_as_grok(sessions_dir / step["sessionId"] / "grok-started-run", step["promptId"])
    else:
        assert step["kind"] == "hook", step["kind"]
        payload = io.BytesIO(json.dumps(step["payload"]).encode())
        assert grok_hook.main(["grok_hook.py"], payload, {"MNGR_AGENT_STATE_DIR": str(state_dir)}, ()) == 0


def replay_session_fixture(state_dir: Path, scenario: str, pass_stride: int | None) -> None:
    """Replay a captured scenario into an agent state dir, with a streamer pass after every `pass_stride`-th step.

    A final pass always runs; `pass_stride=None` runs only that one.
    """
    _, steps = read_session_fixture(scenario)
    for step_index, step in enumerate(steps):
        apply_session_fixture_step(state_dir, scenario, step)
        if pass_stride is not None and step_index % pass_stride == 0:
            grok_transcript_streamer.stream_new_records_locked(state_dir)
    grok_transcript_streamer.stream_new_records_locked(state_dir)
    hook_log = (state_dir / "logs" / "grok_hooks.log").read_text()
    assert " error:" not in hook_log, hook_log


def read_raw_transcript_entries(state_dir: Path) -> list[dict[str, Any]]:
    """The entries of the agent's raw transcript, or none when it has not been written."""
    return read_complete_jsonl_records(state_dir / RAW_TRANSCRIPT_RELATIVE_PATH)


def write_raw_transcript_entries(state_dir: Path, entries: Iterable[Mapping[str, Any]]) -> None:
    raw_transcript_path = state_dir / RAW_TRANSCRIPT_RELATIVE_PATH
    raw_transcript_path.parent.mkdir(parents=True, exist_ok=True)
    raw_transcript_path.write_text(render_jsonl(entries))


def render_jsonl(records: Iterable[Mapping[str, Any]]) -> str:
    """The records as JSONL text, one line each."""
    return "".join(json.dumps(record) + "\n" for record in records)


def read_common_record_extra(record: Mapping[str, Any]) -> Mapping[str, Any]:
    """The `extra` of a common step, or of an observation's one result."""
    return record["results"][0]["extra"] if record["type"] == "observation" else record["extra"]


def describe_common_record(record: Mapping[str, Any], label_by_id: Mapping[str, str]) -> str:
    """One common record in a line: its lane, then a step's source, message, the calls its text belongs to, its tool
    calls and what its `extra` holds, or an observation's tool name, the subagent it started and its flags."""
    extra = read_common_record_extra(record)
    session = label_by_id.get(extra["session_id"], extra["session_id"])
    parent_session_id = extra.get("parent_session_id")
    words = [session if parent_session_id is None else f"{session}<{label_by_id[parent_session_id]}"]
    if record["type"] == "observation":
        subagent_session_id = extra.get("subagent_session_id")
        link = "" if subagent_session_id is None else f"->{label_by_id[subagent_session_id]}"
        words.append(f"result:{extra['tool_name']}{link}")
        flags = ("is_error", "is_truncated", "is_permission_denied", "is_result_missing")
        words.extend(flag for flag in flags if extra.get(flag))
        return " ".join(words)
    words.extend([record["source"], repr(record["message"])])
    if "tool_call_ids" in extra:
        words.append("text_of:" + ",".join(extra["tool_call_ids"]))
    words.extend(f"call:{tool_call['function_name']}" for tool_call in record.get("tool_calls", ()))
    for name in ("prompt_id", "finish_reason", "trigger"):
        if name in extra:
            words.append(f"{name}={label_by_id.get(extra[name], extra[name])}")
    return " ".join(words)


def read_files_under(root: Path) -> dict[str, bytes]:
    """The contents of every file under ``root``, by path relative to it."""
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def read_complete_jsonl_records(path: Path) -> list[dict[str, Any]]:
    """The records on a JSONL file's complete lines, leaving out a last line still being written; none when missing."""
    if not path.is_file():
        return []
    text = path.read_text()
    complete_text = text[: text.rfind("\n") + 1]
    return [json.loads(line) for line in complete_text.splitlines() if line.strip()]


def read_common_transcript_records(state_dir: Path) -> list[dict[str, Any]]:
    """The records in the agent's common transcript, or none when it has not been written."""
    return read_complete_jsonl_records(state_dir / _COMMON_TRANSCRIPT_RELATIVE_PATH)


def read_launch_log_messages(state_dir: Path) -> list[str]:
    """The messages grok_launch.sh logged for the agent, oldest first."""
    return [
        str(record.get("message", "")) for record in read_complete_jsonl_records(state_dir / _LAUNCH_LOG_RELATIVE_PATH)
    ]
