"""Release test: ``mngr usage`` on a real mngr-managed antigravity agent, driven through the ``mngr`` CLI.

The agent runs agy in its Gemini API-key mode against a local stub of the Gemini API that answers every request with
the same ``usageMetadata``, so it needs only the ``agy`` binary on PATH, and no sign-in. An API key has no account
quota, so the agent reports no quota windows.
"""

import http.server
import json
import shutil
import socketserver
import subprocess
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from typing import Final

import pytest

from imbue.mngr.agents.agent_release_testing import agent_state_dir
from imbue.mngr.utils.polling import poll_until
from imbue.mngr.utils.testing import get_short_random_string
from imbue.mngr.utils.testing import init_git_repo
from imbue.mngr.utils.testing import mngr_agent_cleanup
from imbue.mngr.utils.testing import run_mngr_subprocess
from imbue.mngr_antigravity.antigravity_config import QUOTA_FILENAME
from imbue.mngr_antigravity.antigravity_config import ROOT_CONVERSATION_FILENAME
from imbue.mngr_antigravity.antigravity_config import get_antigravity_settings_path
from imbue.mngr_antigravity.resources.testing import build_release_test_env
from imbue.mngr_antigravity.resources.testing import read_installed_agy_version
from imbue.mngr_antigravity.resources.testing import seed_macos_keychains
from imbue.mngr_antigravity_usage.plugin import ANTIGRAVITY_USAGE_SOURCE_NAME
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import EVENTS_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import RAW_TRANSCRIPT_PATH
from imbue.mngr_antigravity_usage.resources.antigravity_usage_emit import to_pricing_model

_CREATE_TIMEOUT_SECONDS: Final[float] = 600.0
_MESSAGE_TIMEOUT_SECONDS: Final[float] = 180.0
_TURN_TIMEOUT_SECONDS: Final[float] = 180.0
_USAGE_TIMEOUT_SECONDS: Final[float] = 90.0
_USAGE_COMMAND_TIMEOUT_SECONDS: Final[float] = 120.0
_CONSUMER: Final[str] = "antigravity_usage_emit.read_request_tokens"
_TURN_MESSAGE: Final[str] = "Reply with just OK."

_PROMPT_TOKENS: Final[int] = 1500
_CACHED_TOKENS: Final[int] = 1000
_RESPONSE_TOKENS: Final[int] = 7
_THINKING_TOKENS: Final[int] = 5
_MODEL_VERSION: Final[str] = "gemini-4-neon"
# The Gemini API counts the cached tokens inside promptTokenCount and the thinking tokens outside candidatesTokenCount.
_STUB_RESPONSE: Final[dict[str, Any]] = {
    "candidates": [{"content": {"role": "model", "parts": [{"text": "OK"}]}, "finishReason": "STOP", "index": 0}],
    "usageMetadata": {
        "promptTokenCount": _PROMPT_TOKENS,
        "cachedContentTokenCount": _CACHED_TOKENS,
        "candidatesTokenCount": _RESPONSE_TOKENS,
        "thoughtsTokenCount": _THINKING_TOKENS,
        "totalTokenCount": _PROMPT_TOKENS + _RESPONSE_TOKENS + _THINKING_TOKENS,
    },
    "modelVersion": _MODEL_VERSION,
}
# One stub request as `mngr usage` buckets it.
_REQUEST_TOKENS: Final[dict[str, int]] = {
    "input": _PROMPT_TOKENS - _CACHED_TOKENS,
    "output": _RESPONSE_TOKENS + _THINKING_TOKENS,
    "cache_read": _CACHED_TOKENS,
    "cache_creation": 0,
}


class _FixedUsageGeminiApiHandler(http.server.BaseHTTPRequestHandler):
    """Answers every Gemini API call, which agy makes as ``streamGenerateContent?alt=sse``, with one ``_STUB_RESPONSE``."""

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        body = b"data: " + json.dumps(_STUB_RESPONSE).encode() + b"\r\n\r\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


class _ThreadedLocalHttpServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


@contextmanager
def _fixed_usage_gemini_api_server() -> Generator[str, None, None]:
    """Run the Gemini API stub on a free local port and yield its base URL."""
    server = _ThreadedLocalHttpServer(("127.0.0.1", 0), _FixedUsageGeminiApiHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _run_mngr(env: dict[str, str], *args: str, timeout: float) -> subprocess.CompletedProcess[str]:
    result = run_mngr_subprocess(*args, env=dict(env), timeout=timeout)
    assert result.returncode == 0, f"mngr {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}"
    return result


def _read_raw_records(state_dir: Path) -> list[dict[str, Any]]:
    raw_path = state_dir / RAW_TRANSCRIPT_PATH
    if not raw_path.exists():
        return []
    return [json.loads(line) for line in raw_path.read_text().splitlines() if line.strip()]


def _read_planner_records_with_usage(state_dir: Path) -> list[dict[str, Any]]:
    return [
        record
        for record in _read_raw_records(state_dir)
        if record.get("type") == "PLANNER_RESPONSE" and isinstance(record.get("usage"), dict)
    ]


def _read_usage_records(env: dict[str, str], agent_name: str) -> list[dict[str, Any]]:
    """The agent's sessions in the antigravity source of `mngr usage`."""
    stdout = _run_mngr(
        env,
        "usage",
        "--no-preserved",
        "--include",
        f'name == "{agent_name}"',
        "--format",
        "json",
        "--detail",
        timeout=_USAGE_COMMAND_TIMEOUT_SECONDS,
    ).stdout
    view = json.loads(stdout.strip().splitlines()[-1])
    return [
        record
        for source in view["sources"]
        if source["source"] == ANTIGRAVITY_USAGE_SOURCE_NAME
        for record in source["sessions"]
    ]


@pytest.mark.release
@pytest.mark.harness_internals(harness="antigravity")
@pytest.mark.tmux
@pytest.mark.rsync
@pytest.mark.timeout(900)
def test_mngr_usage_reports_each_agy_request_s_tokens_as_api_key_cost(tmp_path: Path) -> None:
    if shutil.which("agy") is None:
        pytest.skip("Release test requires the `agy` binary on PATH.")

    env = build_release_test_env(tmp_path)
    home = Path(env["HOME"])
    settings_path = get_antigravity_settings_path(home)
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps({"modelProvider": "gemini"}))
    seed_macos_keychains(home)
    work_dir = tmp_path / "work"
    init_git_repo(work_dir, initial_commit=True)
    agent_name = f"antigravity-usage-{get_short_random_string()}"
    drift = f"(agy version: {read_installed_agy_version()}; consumer: {_CONSUMER})"

    with _fixed_usage_gemini_api_server() as base_url, mngr_agent_cleanup(agent_name, env=dict(env)):
        _run_mngr(
            env,
            "create",
            agent_name,
            "antigravity",
            "--no-connect",
            "--yes",
            "--no-ensure-clean",
            "--source",
            str(work_dir),
            "--env",
            "GEMINI_API_KEY=fake-key-for-local-stub",
            "--env",
            f"GOOGLE_GEMINI_BASE_URL={base_url}",
            timeout=_CREATE_TIMEOUT_SECONDS,
        )
        state_dir = agent_state_dir(Path(env["MNGR_HOST_DIR"]))
        _run_mngr(env, "message", agent_name, "--message", _TURN_MESSAGE, timeout=_MESSAGE_TIMEOUT_SECONDS)
        assert poll_until(
            lambda: len(_read_planner_records_with_usage(state_dir)) > 0,
            timeout=_TURN_TIMEOUT_SECONDS,
            poll_interval=1.0,
        ), f"no planner record with usage reached the raw transcript: {_read_raw_records(state_dir)} {drift}"

        last_records: list[list[dict[str, Any]]] = [[]]

        def is_reported() -> bool:
            request_count = len(_read_planner_records_with_usage(state_dir))
            last_records[0] = _read_usage_records(env, agent_name)
            expected_tokens = {bucket: request_count * count for bucket, count in _REQUEST_TOKENS.items()}
            return len(last_records[0]) == 1 and last_records[0][0]["tokens"] == expected_tokens

        is_usage_reported = poll_until(is_reported, timeout=_USAGE_TIMEOUT_SECONDS, poll_interval=3.0)
        planner_records = _read_planner_records_with_usage(state_dir)
        events_path = state_dir / EVENTS_PATH
        usage_events_text = events_path.read_text() if events_path.exists() else "(none)"
        root_conversation_id = (state_dir / ROOT_CONVERSATION_FILENAME).read_text().strip()
        quota_path = state_dir / QUOTA_FILENAME
        recorded_quota_text = quota_path.read_text() if quota_path.exists() else "(none)"

    assert [
        {
            "input": record["usage"].get("input_tokens"),
            "output": record["usage"].get("output_tokens"),
            "cache_read": record["usage"].get("cache_read_tokens"),
            "cache_creation": record["usage"].get("cache_write_tokens", 0),
        }
        for record in planner_records
    ] == [_REQUEST_TOKENS] * len(planner_records), (
        f"{_CONSUMER} takes agy's input_tokens as the prompt less its cached tokens and its output_tokens as the "
        f"response plus the thinking tokens; for the stub's usageMetadata {_STUB_RESPONSE['usageMetadata']} the "
        f"planner records carry {[record['usage'] for record in planner_records]} {drift}"
    )
    assert is_usage_reported, (
        f"mngr usage never reported one session with {len(planner_records)} x {_REQUEST_TOKENS}; last records: "
        f"{last_records[0]}; usage events: {usage_events_text} {drift}"
    )
    (usage_record,) = last_records[0]
    assert usage_record["session_id"] == root_conversation_id
    assert usage_record["cost_mode"] == "API_KEY"
    assert usage_record["model"] == to_pricing_model(_MODEL_VERSION), (
        f"the stub's modelVersion {_MODEL_VERSION!r} reached mngr usage as {usage_record['model']!r}; the planner "
        f"records name {[record.get('model_name') for record in planner_records]} {drift}"
    )
    assert "rate_limits" not in usage_events_text, (
        f"agy on a Gemini API key has no account quota, yet mngr usage was given quota windows: usage events "
        f"{usage_events_text}; quota recorded from agy's statusLine: {recorded_quota_text} {drift}"
    )
