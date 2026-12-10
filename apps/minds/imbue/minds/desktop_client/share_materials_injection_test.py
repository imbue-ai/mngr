import base64
import json
import queue
import shutil
import subprocess
import threading
import tomllib
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from pathlib import Path

import httpx2
import pytest
from pydantic import Field

from imbue.minds.desktop_client.api_models import SharingGrantList
from imbue.minds.desktop_client.api_models import SharingGrantsDocument
from imbue.minds.desktop_client.data_types import ShareGatewayState
from imbue.minds.desktop_client.identity_records import IdentityRecord
from imbue.minds.desktop_client.share_materials_injection import AnyGrantsDocument
from imbue.minds.desktop_client.share_materials_injection import GrantsDocumentRead
from imbue.minds.desktop_client.share_materials_injection import GuardedGrantsWrite
from imbue.minds.desktop_client.share_materials_injection import MachineSharingLockRegistry
from imbue.minds.desktop_client.share_materials_injection import ShareAgentProbe
from imbue.minds.desktop_client.share_materials_injection import ShareFileWriteOutcome
from imbue.minds.desktop_client.share_materials_injection import ShareGatewayStatus
from imbue.minds.desktop_client.share_materials_injection import ShareGrantsUnreadableError
from imbue.minds.desktop_client.share_materials_injection import ShareGrantsWrite
from imbue.minds.desktop_client.share_materials_injection import ShareInjectionError
from imbue.minds.desktop_client.share_materials_injection import ShareStateReader
from imbue.minds.desktop_client.share_materials_injection import ShareStateUnreadError
from imbue.minds.desktop_client.share_materials_injection import ShareWorkspaceTooNewError
from imbue.minds.desktop_client.share_materials_injection import _is_grants_written_through_route
from imbue.minds.desktop_client.share_materials_injection import build_share_env_text
from imbue.minds.desktop_client.share_materials_injection import clear_share_materials_from_agent
from imbue.minds.desktop_client.share_materials_injection import clear_share_publication_from_agent
from imbue.minds.desktop_client.share_materials_injection import clear_share_publication_then_read_share_state
from imbue.minds.desktop_client.share_materials_injection import is_share_gateway_status_stale
from imbue.minds.desktop_client.share_materials_injection import parse_share_gateway_status
from imbue.minds.desktop_client.share_materials_injection import provision_share_files_in_agent
from imbue.minds.desktop_client.share_materials_injection import read_share_gateway_status_from_agent
from imbue.minds.desktop_client.share_materials_injection import read_share_grants_from_agent
from imbue.minds.desktop_client.share_materials_injection import read_share_grants_text
from imbue.minds.desktop_client.share_materials_injection import read_share_state
from imbue.minds.desktop_client.share_materials_injection import read_share_state_from_agent
from imbue.minds.desktop_client.share_materials_injection import render_grants_document_toml
from imbue.minds.desktop_client.share_materials_injection import render_grants_toml
from imbue.minds.desktop_client.share_materials_injection import render_share_identities_json
from imbue.minds.desktop_client.share_materials_injection import write_share_files
from imbue.minds.desktop_client.share_materials_injection import write_share_files_then_read_share_state
from imbue.minds.desktop_client.testing import WORKSPACE_STATUS_NOT_FOUND
from imbue.minds.desktop_client.testing import WorkspaceDirectoryMngrCaller
from imbue.minds.desktop_client.testing import exec_json_envelope
from imbue.minds.desktop_client.testing import make_fake_workspace_routes_client
from imbue.minds.desktop_client.testing import make_share_workspace
from imbue.minds.desktop_client.testing import routing_workspace_forward
from imbue.minds.desktop_client.testing import too_new_workspace_routes_client
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.minds.desktop_client.workspace_routes import BoundWorkspaceRoutes
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.minds.desktop_client.workspace_routes import bind_workspace_routes
from imbue.minds.utils.mngr_caller import MngrCallResult
from imbue.minds.utils.mngr_caller import MngrCaller
from imbue.minds.utils.testing import RecordingMngrCaller
from imbue.mngr.primitives import AgentId
from imbue.mngr.utils.polling import poll_until
from imbue.mngr_forward.proxy_pages import PROXY_REASON_HEADER

# The grants write runs under `flock`, which util-linux provides in the Linux
# containers the production path targets but macOS does not ship; the tests
# that execute that script locally need it on PATH.
_requires_flock = pytest.mark.skipif(shutil.which("flock") is None, reason="the flock binary is not installed")


class _ExecutingMngrCaller(MngrCaller):
    """Caller that actually runs the exec'd shell command in a local directory.

    ``mngr exec`` argv is ``["exec", <agent>, <command>, ...flags]``; the
    command (argv[2]) is run under bash with the given directory as the
    workspace root, so the real write/read shell behavior -- mktemp, atomic
    mv, `|| true` -- is exercised without any mngr or container.

    Faithful to the CLI's stdout contract, which is what makes reads through
    this double meaningful: human format appends mngr's own ``Command
    succeeded on agent <name>`` status line to stdout (the pollution that once
    made every raw grants read parse as malformed), and ``--format json``
    wraps the command's output in the result envelope.
    """

    work_dir: Path = Field(frozen=True, description="Directory standing in for the workspace root")

    def call(
        self,
        argv: Sequence[str],
        timeout: float | None = None,
        env_overrides: Mapping[str, str] | None = None,
        cwd: Path | None = None,
    ) -> MngrCallResult:
        completed = subprocess.run(
            ["bash", "-c", argv[2]],
            cwd=self.work_dir,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        is_json_format = "json" in argv and "--format" in argv
        if is_json_format:
            envelope = {
                "results": [
                    {
                        "agent": argv[1],
                        "stdout": completed.stdout,
                        "stderr": completed.stderr,
                        "success": completed.returncode == 0,
                    }
                ]
            }
            return MngrCallResult(returncode=completed.returncode, stdout=json.dumps(envelope), stderr="")
        trailer = f"Command succeeded on agent {argv[1]}\n" if completed.returncode == 0 else ""
        return MngrCallResult(
            returncode=completed.returncode, stdout=completed.stdout + trailer, stderr=completed.stderr
        )


_DOMAIN = "host-" + "a" * 32 + "." + "b" * 32 + ".us1.shares.example"


def test_build_share_env_text_matches_the_gateway_contract() -> None:
    text = build_share_env_text(
        workspace_domain=_DOMAIN,
        relay_token="tok-123",
        connector_url="https://connector.example",
        broker_url="https://accounts.example",
        chrome_origin="https://connector.example",
    )
    assert f"export SHARE_WORKSPACE_DOMAIN={_DOMAIN}\n" in text
    assert "SHARE_RELAY_ENDPOINT" not in text
    assert "export SHARE_RELAY_TOKEN=tok-123\n" in text
    assert "export SHARE_CONNECTOR_URL=https://connector.example\n" in text
    assert "export SHARE_BROKER_URL=https://accounts.example\n" in text
    assert "export SHARE_CHROME_ORIGIN=https://connector.example\n" in text


def test_build_share_env_text_omits_the_chrome_origin_line_when_empty() -> None:
    text = build_share_env_text(
        workspace_domain=_DOMAIN,
        relay_token="tok-123",
        connector_url="https://connector.example",
        broker_url="https://accounts.example",
        chrome_origin="",
    )
    assert "SHARE_CHROME_ORIGIN" not in text


def test_render_grants_toml_emits_valid_toml_with_quoted_entries() -> None:
    rendered = render_grants_toml(
        {"emails": ['weird"quote@example.com'], "email_domains": ["partner.org"]},
        {"my-app": {"emails": ["carol@example.com"], "email_domains": []}},
    )
    parsed = tomllib.loads(rendered)
    assert parsed["workspace"]["emails"] == ['weird"quote@example.com']
    assert parsed["workspace"]["email_domains"] == ["partner.org"]
    assert parsed["services"]["my-app"]["emails"] == ["carol@example.com"]


def test_provision_writes_all_share_files_in_one_exec() -> None:
    caller = RecordingMngrCaller()
    agent_id = AgentId()
    grants_text = "[workspace]\nemails = []\n"
    env_text = "export SHARE_WORKSPACE_DOMAIN=x\n"

    provision_share_files_in_agent(agent_id, grants_text, None, env_text, caller)

    # One exec carries everything -- this is the whole point (each exec pays a
    # full mngr process + SSH round trip on remote hosts).
    assert len(caller.calls) == 1
    command = caller.calls[0][2]
    assert "share_grants.toml" in command
    assert "data/.secrets/share.env" in command
    # The contents ride base64-encoded so emails and tokens never need shell quoting.
    assert base64.b64encode(grants_text.encode()).decode("ascii") in command
    assert base64.b64encode(env_text.encode()).decode("ascii") in command
    # share.env is written LAST: the gateway brings the stack up the moment it
    # appears, so the grants must already be in place by then.
    assert command.index("share_grants.toml") < command.index("data/.secrets/share.env")
    # The grants write runs under the lock every in-container grants writer
    # takes, so it can never interleave with the gateway's invite upgrade.
    assert "flock data/.secrets/share_grants.toml.lock sh -c " in command
    # The owner's identity rides requests, never a file in the workspace.
    assert "owner_email" not in command


def test_render_share_identities_json_carries_each_grantees_email_and_name_by_id() -> None:
    rendered = render_share_identities_json(
        {
            "user-b": IdentityRecord(user_id="user-b", email=None, display_name="Bea", profile_picture_url="x"),
            "user-a": IdentityRecord(user_id="user-a", email="al@example.com", display_name=None),
        }
    )

    # Ids are sorted so an unchanged set renders byte-identically.
    assert json.loads(rendered) == {
        "version": 1,
        "identities": {
            "user-a": {"email": "al@example.com", "display_name": None},
            "user-b": {"email": None, "display_name": "Bea"},
        },
    }
    assert rendered.index("user-a") < rendered.index("user-b")


def test_provision_writes_the_identities_before_the_grants_they_belong_to() -> None:
    caller = RecordingMngrCaller()
    identities_text = render_share_identities_json({})

    provision_share_files_in_agent(AgentId(), "[workspace]\n", identities_text, "export A=b\n", caller)

    assert len(caller.calls) == 1
    command = caller.calls[0][2]
    assert base64.b64encode(identities_text.encode()).decode("ascii") in command
    assert (
        command.index("share_identities.json")
        < command.index("share_grants.toml")
        < command.index("data/.secrets/share.env")
    )


def test_provision_refuses_identities_without_the_grants_they_belong_to() -> None:
    caller = RecordingMngrCaller()

    with pytest.raises(ShareInjectionError, match="without the grants"):
        provision_share_files_in_agent(AgentId(), None, render_share_identities_json({}), "export A=b\n", caller)

    assert caller.calls == []


def test_provision_omits_the_grants_document_on_a_share_env_only_write() -> None:
    # A stale-domain repair rewrites share.env and must leave the grants the
    # workspace holds untouched.
    caller = RecordingMngrCaller()

    provision_share_files_in_agent(AgentId(), None, None, "export A=b\n", caller)

    command = caller.calls[0][2]
    assert "data/.secrets/share.env" in command
    assert "share_grants.toml" not in command


def test_provision_refuses_a_write_with_nothing_to_write() -> None:
    caller = RecordingMngrCaller()

    with pytest.raises(ShareInjectionError):
        provision_share_files_in_agent(AgentId(), None, None, None, caller)

    assert caller.calls == []


def test_provision_omits_share_env_on_a_grants_only_update() -> None:
    caller = RecordingMngrCaller()

    provision_share_files_in_agent(AgentId(), "[workspace]\n", None, None, caller)

    command = caller.calls[0][2]
    assert "share_grants.toml" in command
    assert "share.env" not in command


def test_provision_raises_on_exec_failure() -> None:
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stderr="boom"))

    with pytest.raises(ShareInjectionError):
        provision_share_files_in_agent(AgentId(), "[workspace]\n", None, "export A=b\n", caller)


@_requires_flock
def test_provision_writes_the_grants_under_the_lock_and_share_env_beside_them(tmp_path: Path) -> None:
    caller = _ExecutingMngrCaller(work_dir=tmp_path)

    provision_share_files_in_agent(AgentId(), "[workspace]\n", None, "export A=b\n", caller)

    assert (tmp_path / "data" / ".secrets" / "share_grants.toml").read_text() == "[workspace]\n"
    assert (tmp_path / "data" / ".secrets" / "share.env").read_text() == "export A=b\n"
    # The lock file the flock'd write created is the one the gateway locks too.
    assert (tmp_path / "data" / ".secrets" / "share_grants.toml.lock").exists()


@_requires_flock
def test_provision_grants_failure_stops_share_env_from_landing(tmp_path: Path) -> None:
    # A failed grants write must surface as an error with share.env unpublished.
    caller = _ExecutingMngrCaller(work_dir=tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / ".secrets").write_text("not a directory")

    with pytest.raises(ShareInjectionError):
        provision_share_files_in_agent(AgentId(), "[workspace]\n", None, "export A=b\n", caller)

    assert not (tmp_path / "data" / ".secrets" / "share.env").exists()


def test_read_share_grants_returns_none_when_absent(tmp_path: Path) -> None:
    # `|| true` folds the absent-file case into rc 0 with empty command stdout
    # inside the envelope -- and mngr's own status line must not read as content.
    caller = _ExecutingMngrCaller(work_dir=tmp_path)

    assert read_share_grants_from_agent(AgentId(), caller, 5.0) is None


@_requires_flock
def test_read_share_grants_round_trips_the_document_through_the_exec_envelope(tmp_path: Path) -> None:
    # The read rides --format json precisely because human-format mngr exec
    # appends "Command succeeded on agent <name>" to stdout; a raw read parsed
    # that trailer as part of the document and reported valid grants malformed.
    grants_text = render_grants_toml({"emails": ["a@example.com"], "email_domains": []}, {})
    caller = _ExecutingMngrCaller(work_dir=tmp_path)
    agent_id = AgentId()
    provision_share_files_in_agent(agent_id, grants_text, None, None, caller)

    assert read_share_grants_from_agent(agent_id, caller, 5.0) == grants_text


def test_read_share_grants_requests_the_json_envelope() -> None:
    grants_text = "[workspace]\nemails = []\n"
    recording = RecordingMngrCaller(
        result=MngrCallResult(
            returncode=0,
            stdout=json.dumps({"results": [{"agent": "a", "stdout": grants_text, "stderr": "", "success": True}]}),
        )
    )

    assert read_share_grants_from_agent(AgentId(), recording, 5.0) == grants_text
    assert recording.calls[0][-2:] == ["--format", "json"]


def test_read_share_grants_raises_on_exec_failure() -> None:
    # A failed exec must stay distinguishable from an absent document, or a
    # caller could mistake an unreadable policy for an empty one.
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stderr="offline"))

    with pytest.raises(ShareInjectionError):
        read_share_grants_from_agent(AgentId(), caller, 5.0)


def test_read_share_grants_raises_on_an_unrecognized_exec_envelope() -> None:
    # rc 0 with stdout that is not the JSON envelope (e.g. an mngr that
    # ignored --format) is "the read never landed", never file content.
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout="[workspace]\nnot an envelope"))

    with pytest.raises(ShareInjectionError):
        read_share_grants_from_agent(AgentId(), caller, 5.0)


_SHARING_ROUTE = ("GET", "/api/workspace/sharing")


def _sharing_answer(grants: Mapping[str, object] | None, grants_error: str = "") -> httpx2.Response:
    return httpx2.Response(200, json={"is_shared": True, "grants": grants, "grants_error": grants_error})


def test_the_grants_of_a_workspace_that_serves_the_sharing_route_are_read_through_it_and_no_command_runs() -> None:
    agent_id = AgentId()
    caller = RecordingMngrCaller()
    grants = {
        "workspace": {"users": ["user-1"], "emails": ["a@example.com"], "email_domains": []},
        "services": {"notes": {"users": [], "emails": [], "email_domains": ["example.org"]}},
    }
    requests, handler = routing_workspace_forward({_SHARING_ROUTE: _sharing_answer(grants)})
    routes = bind_workspace_routes(make_fake_workspace_routes_client(handler), agent_id)

    grants_text = read_share_grants_text(str(agent_id), caller, routes, 5.0)

    assert grants_text is not None
    assert tomllib.loads(grants_text) == grants
    assert workspace_route_requests(requests) == [_SHARING_ROUTE]
    assert caller.calls == []


def test_a_workspace_whose_sharing_route_answers_no_grants_document_has_none() -> None:
    agent_id = AgentId()
    caller = RecordingMngrCaller()
    _, handler = routing_workspace_forward({_SHARING_ROUTE: _sharing_answer(None)})
    routes = bind_workspace_routes(make_fake_workspace_routes_client(handler), agent_id)

    assert read_share_grants_text(str(agent_id), caller, routes, 5.0) is None
    assert caller.calls == []


@pytest.mark.parametrize(
    "sharing_answer",
    [
        _sharing_answer(None, grants_error="UNREADABLE"),
        httpx2.Response(500, json={"detail": "the grants could not be read", "code": "READ_FAILED"}),
        httpx2.Response(502, headers={PROXY_REASON_HEADER: "UNREACHABLE"}),
    ],
)
def test_grants_the_sharing_route_cannot_answer_are_an_error_and_the_command_is_not_run(
    sharing_answer: httpx2.Response,
) -> None:
    agent_id = AgentId()
    caller = RecordingMngrCaller()
    _, handler = routing_workspace_forward({_SHARING_ROUTE: sharing_answer})
    routes = bind_workspace_routes(make_fake_workspace_routes_client(handler), agent_id)

    with pytest.raises(ShareInjectionError):
        read_share_grants_text(str(agent_id), caller, routes, 5.0)

    assert caller.calls == []


def test_the_grants_of_a_workspace_from_before_the_sharing_route_are_read_by_the_command() -> None:
    agent_id = AgentId()
    grants_text = "[workspace]\nemails = []\n"
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=exec_json_envelope(grants_text)))
    requests, handler = routing_workspace_forward({}, status=WORKSPACE_STATUS_NOT_FOUND)
    routes = bind_workspace_routes(make_fake_workspace_routes_client(handler), agent_id)

    assert read_share_grants_text(str(agent_id), caller, routes, 5.0) == grants_text
    assert workspace_route_requests(requests) == []
    assert len(caller.calls) == 1


def test_read_share_state_reports_no_document_when_absent(tmp_path: Path) -> None:
    # An absent file is a negative answer inside the envelope -- and mngr's own
    # status line must not read as content.
    caller = _ExecutingMngrCaller(work_dir=tmp_path)

    state = read_share_state_from_agent(AgentId(), caller)

    assert state.grants_toml_text is None
    assert state.has_share_env is False


@_requires_flock
def test_read_share_state_round_trips_the_document_through_the_exec_envelope(tmp_path: Path) -> None:
    # The read rides --format json precisely because human-format mngr exec
    # appends "Command succeeded on agent <name>" to stdout, which a raw read
    # would take for part of the document.
    grants_text = render_grants_toml({"emails": ["a@example.com"], "email_domains": []}, {})
    caller = _ExecutingMngrCaller(work_dir=tmp_path)
    agent_id = AgentId()
    provision_share_files_in_agent(agent_id, grants_text, None, "export A=b\n", caller)

    state = read_share_state_from_agent(agent_id, caller)

    assert state.grants_toml_text == grants_text
    assert state.has_share_env is True


def test_read_share_state_requests_the_json_envelope_without_starting_the_workspace() -> None:
    envelope = json.dumps(
        {
            "results": [
                {
                    "agent": "a",
                    "stdout": "MNGR_SHARE_GATEWAY=1\nMNGR_SHARE_ENV=0\nMNGR_SHARE_GRANTS_B64=ABSENT\n",
                    "stderr": "",
                    "success": True,
                }
            ]
        }
    )
    recording = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=envelope))

    state = read_share_state_from_agent(AgentId(), recording)

    assert state.has_gateway is True
    assert state.has_share_env is False
    assert state.grants_toml_text is None
    assert recording.calls[0][-3:] == ["--no-start", "--format", "json"]


def test_read_share_state_raises_on_exec_failure() -> None:
    # A failed exec must stay distinguishable from an absent document, or a
    # caller could mistake an unreadable policy for an empty one.
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stderr="offline"))

    with pytest.raises(ShareStateUnreadError):
        read_share_state_from_agent(AgentId(), caller)


def test_read_share_state_raises_on_an_unrecognized_exec_envelope() -> None:
    # rc 0 with stdout that is not the JSON envelope (e.g. an mngr that
    # ignored --format) is "the read never landed", never file content.
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout="[workspace]\nnot an envelope"))

    with pytest.raises(ShareStateUnreadError):
        read_share_state_from_agent(AgentId(), caller)


def test_read_share_state_raises_when_the_probe_markers_are_missing() -> None:
    # A well-formed envelope around output that is not the probe's (a shell
    # that printed something else) says nothing about the share state.
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=exec_json_envelope("[workspace]\n")))

    with pytest.raises(ShareStateUnreadError):
        read_share_state_from_agent(AgentId(), caller)


def test_clear_share_publication_keeps_the_grants_document_and_is_best_effort() -> None:
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stderr="offline"))

    clear_share_publication_from_agent(AgentId(), caller)

    joined = " ".join(caller.calls[0])
    assert "rm -f" in joined
    assert "--no-start" in joined
    assert "data/.secrets/share.env" in joined
    # The gateway's status file goes with share.env: its verdict belongs to the
    # publication that just ended.
    assert "data/.state/share_gateway/status.json" in joined
    # The grants document survives unpublishing.
    assert "share_grants.toml" not in joined


def test_clear_share_materials_removes_the_grants_document_too() -> None:
    # Unlinking the account that made the grants takes them with it.
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stderr="offline"))

    clear_share_materials_from_agent(AgentId(), caller)

    joined = " ".join(caller.calls[0])
    assert "rm -f" in joined
    assert "--no-start" in joined
    assert "data/.secrets/share.env" in joined
    assert "data/.state/share_gateway/status.json" in joined
    assert "data/.secrets/share_grants.toml" in joined
    assert "data/.secrets/share_identities.json" in joined


def test_writes_use_a_unique_tmp_name_per_write() -> None:
    # A fixed `<path>.tmp` shared by concurrent writers interleaves their
    # bytes; every write clause must mint its tmp name via mktemp instead.
    caller = RecordingMngrCaller()

    provision_share_files_in_agent(AgentId(), "[workspace]\n", None, "export A=b\n", caller)

    command = caller.calls[0][2]
    assert "mktemp data/.secrets/.share_grants.toml.XXXXXX" in command
    assert "mktemp data/.secrets/.share.env.XXXXXX" in command
    assert ".tmp" not in command


@_requires_flock
def test_concurrent_grant_writes_never_corrupt_the_file(tmp_path: Path) -> None:
    caller = _ExecutingMngrCaller(work_dir=tmp_path)
    agent_id = AgentId()
    payload_a = render_grants_toml({"emails": ["a@example.com"], "email_domains": []}, {})
    payload_b = render_grants_toml({"emails": ["b@example.com"], "email_domains": ["partner.org"]}, {})

    # Release both writers together on every round to maximize overlap.
    barrier = threading.Barrier(2)
    write_errors: list[Exception] = []

    def _write_repeatedly(payload: str) -> None:
        for _ in range(10):
            try:
                barrier.wait(timeout=30)
                provision_share_files_in_agent(agent_id, payload, None, None, caller)
            except (ShareInjectionError, threading.BrokenBarrierError) as exc:
                write_errors.append(exc)
                return

    threads = [threading.Thread(target=_write_repeatedly, args=(payload,)) for payload in (payload_a, payload_b)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert write_errors == []
    final_text = (tmp_path / "data" / ".secrets" / "share_grants.toml").read_text()
    # The surviving document is always one writer's payload in full -- a valid
    # parse alone would not catch a last-writer-wins mix of the two.
    assert final_text in (payload_a, payload_b)
    tomllib.loads(final_text)


def test_probe_reports_everything_absent_in_an_empty_workspace(tmp_path: Path) -> None:
    caller = _ExecutingMngrCaller(work_dir=tmp_path)

    probe = read_share_state_from_agent(AgentId(), caller)

    assert probe.has_gateway is False
    assert probe.has_share_env is False
    assert probe.grants_toml_text is None


@_requires_flock
def test_probe_round_trips_the_full_share_state_in_one_exec(tmp_path: Path) -> None:
    caller = _ExecutingMngrCaller(work_dir=tmp_path)
    (tmp_path / "system" / "services" / "share_gateway").mkdir(parents=True)
    grants_text = render_grants_toml({"emails": ["a@example.com"], "email_domains": []}, {})
    provision_share_files_in_agent(AgentId(), grants_text, None, "export A=b\n", caller)

    probe = read_share_state_from_agent(AgentId(), caller)

    assert probe.has_gateway is True
    assert probe.has_share_env is True
    assert probe.grants_toml_text == grants_text


def test_probe_treats_an_empty_grants_file_as_absent(tmp_path: Path) -> None:
    # A present-but-empty document grants nobody, so the probe reports it as
    # None just like an absent one. The checked read keeps this safe: a failed
    # read reports UNREADABLE (and raises), so an empty value can only mean a
    # genuinely empty file.
    caller = _ExecutingMngrCaller(work_dir=tmp_path)
    (tmp_path / "system" / "services" / "share_gateway").mkdir(parents=True)
    secrets_dir = tmp_path / "data" / ".secrets"
    secrets_dir.mkdir(parents=True)
    (secrets_dir / "share.env").write_text("export A=b\n")
    (secrets_dir / "share_grants.toml").write_text("")

    probe = read_share_state_from_agent(AgentId(), caller)

    assert probe.has_gateway is True
    assert probe.has_share_env is True
    assert probe.grants_toml_text is None


def test_probe_raises_on_an_undecodable_grants_payload() -> None:
    # An unreadable existing policy must never be mistaken for an absent one:
    # the caller would otherwise overwrite grants nobody ever saw.
    envelope = json.dumps(
        {
            "results": [
                {
                    "agent": "a",
                    "stdout": "MNGR_SHARE_GATEWAY=1\nMNGR_SHARE_ENV=1\nMNGR_SHARE_GRANTS_B64=@@not-base64@@\n",
                    "stderr": "",
                    "success": True,
                }
            ]
        }
    )
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=envelope))

    with pytest.raises(ShareGrantsUnreadableError):
        read_share_state_from_agent(AgentId(), caller)


def test_probe_raises_when_the_grants_file_exists_but_cannot_be_read() -> None:
    # The script's checked read reports UNREADABLE (rather than an empty value)
    # when the document exists but the read fails; the parser must raise, or
    # the caller's data-loss guard would treat the unreadable policy as absent
    # and silently overwrite it.
    envelope = json.dumps(
        {
            "results": [
                {
                    "agent": "a",
                    "stdout": "MNGR_SHARE_GATEWAY=1\nMNGR_SHARE_ENV=1\nMNGR_SHARE_GRANTS_B64=UNREADABLE\n",
                    "stderr": "",
                    "success": True,
                }
            ]
        }
    )
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=0, stdout=envelope))

    with pytest.raises(ShareGrantsUnreadableError):
        read_share_state_from_agent(AgentId(), caller)


def test_lock_registry_returns_one_lock_per_host() -> None:
    registry = MachineSharingLockRegistry()

    lock_a_first = registry.get_lock("host-" + "a" * 32)
    lock_a_second = registry.get_lock("host-" + "a" * 32)
    lock_b = registry.get_lock("host-" + "b" * 32)

    assert lock_a_first is lock_a_second
    assert lock_a_first is not lock_b


def test_parse_share_gateway_status_reads_the_runner_document() -> None:
    status = parse_share_gateway_status(
        json.dumps(
            {
                "state": "retrying",
                "workspace_domain": "abc.def.us1.example",
                "failed_attempt_count": 3,
                "last_error": "no relay assignment available yet",
                "next_retry_at": "2026-09-13T12:01:00+00:00",
                "updated_at": "2026-09-13T12:00:00+00:00",
            }
        )
    )

    assert status is not None
    assert status.state == "retrying"
    assert status.failed_attempt_count == 3
    assert status.last_error == "no relay assignment available yet"
    assert status.next_retry_at == "2026-09-13T12:01:00+00:00"
    assert status.updated_at == datetime(2026, 9, 13, 12, 0, tzinfo=timezone.utc)


def test_an_up_status_goes_stale_once_the_runners_minute_stamp_is_old() -> None:
    """Only an "up" the runner stopped restamping is disbelieved; retrying, halted, and unstamped statuses stand."""
    now = datetime(2026, 11, 9, 0, 10, tzinfo=timezone.utc)
    fresh_up = ShareGatewayStatus(
        state=ShareGatewayState.UP, updated_at=datetime(2026, 11, 9, 0, 8, 30, tzinfo=timezone.utc)
    )
    stale_up = ShareGatewayStatus(
        state=ShareGatewayState.UP, updated_at=datetime(2026, 11, 8, 20, 47, 46, tzinfo=timezone.utc)
    )
    # A naive stamp is read as UTC.
    naive_stale_up = ShareGatewayStatus(state=ShareGatewayState.UP, updated_at=datetime(2026, 11, 8, 20, 47, 46))
    assert is_share_gateway_status_stale(fresh_up, now) is False
    assert is_share_gateway_status_stale(stale_up, now) is True
    assert is_share_gateway_status_stale(naive_stale_up, now) is True
    assert is_share_gateway_status_stale(ShareGatewayStatus(state=ShareGatewayState.UP), now) is False
    old_halt = ShareGatewayStatus(
        state=ShareGatewayState.HALTED, updated_at=datetime(2026, 11, 8, 20, 47, 46, tzinfo=timezone.utc)
    )
    assert is_share_gateway_status_stale(old_halt, now) is False


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "not json",
        "[1, 2]",
        '{"state": "up", "failed_attempt_count": "many"}',
        '{"state": "exploded", "failed_attempt_count": 1}',
        '{"failed_attempt_count": 1}',
        '{"state": "up", "updated_at": "soon"}',
    ],
)
def test_parse_share_gateway_status_tolerates_garbage(raw: str) -> None:
    assert parse_share_gateway_status(raw) is None


def test_read_share_gateway_status_round_trips_through_the_workspace(tmp_path: Path) -> None:
    caller = _ExecutingMngrCaller(work_dir=tmp_path)
    assert read_share_gateway_status_from_agent(AgentId(), caller) is None

    status_dir = tmp_path / "data" / ".state" / "share_gateway"
    status_dir.mkdir(parents=True)
    (status_dir / "status.json").write_text(
        json.dumps(
            {"state": "halted", "failed_attempt_count": 1, "last_error": "refused (400)", "next_retry_at": None}
        )
    )

    status = read_share_gateway_status_from_agent(AgentId(), caller)

    assert status is not None
    assert status.state == "halted"
    assert status.next_retry_at is None


def test_read_share_gateway_status_is_none_on_exec_failure() -> None:
    caller = RecordingMngrCaller(result=MngrCallResult(returncode=1, stderr="offline"))

    assert read_share_gateway_status_from_agent(AgentId(), caller) is None
    assert caller.calls[0][-3:] == ["--no-start", "--format", "json"]


def _too_new_workspace() -> tuple[list[httpx2.Request], RecordingMngrCaller, AgentId, BoundWorkspaceRoutes | None]:
    """A workspace whose shell names a compatibility number this build does not know, and what it was sent."""
    agent_id = AgentId()
    requests, too_new_routes = too_new_workspace_routes_client()
    return requests, RecordingMngrCaller(), agent_id, bind_workspace_routes(too_new_routes, agent_id)


def test_the_share_state_of_a_workspace_that_is_too_new_is_not_read_by_route_or_by_command() -> None:
    requests, caller, agent_id, routes = _too_new_workspace()

    with pytest.raises(ShareStateUnreadError) as raised:
        read_share_state(str(agent_id), caller, routes, ShareStateReader())

    assert str(raised.value) == NEWER_WORKSPACE_SENTENCE
    assert workspace_route_requests(requests) == []
    assert caller.calls == []


def test_the_grants_of_a_workspace_that_is_too_new_are_not_read_by_route_or_by_command() -> None:
    requests, caller, agent_id, routes = _too_new_workspace()

    # Its own error: a caller that reads an unreadable document as an empty one must not read this as one.
    with pytest.raises(ShareWorkspaceTooNewError) as raised:
        read_share_grants_text(str(agent_id), caller, routes, 5.0)

    assert str(raised.value) == NEWER_WORKSPACE_SENTENCE
    assert workspace_route_requests(requests) == []
    assert caller.calls == []


def test_the_grants_route_of_a_workspace_that_is_too_new_is_refused_and_not_left_to_the_command() -> None:
    requests, _, agent_id, routes = _too_new_workspace()

    with pytest.raises(ShareWorkspaceTooNewError) as raised:
        _is_grants_written_through_route(
            str(agent_id), ShareGrantsWrite(document=SharingGrantsDocument(), identities={}), routes
        )

    assert str(raised.value) == NEWER_WORKSPACE_SENTENCE
    assert workspace_route_requests(requests) == []


@pytest.mark.parametrize(
    "grants_write", [None, ShareGrantsWrite(document=SharingGrantsDocument(), identities={})], ids=["env", "all"]
)
def test_no_share_file_is_written_into_a_workspace_that_is_too_new(grants_write: ShareGrantsWrite | None) -> None:
    requests, caller, agent_id, routes = _too_new_workspace()

    with pytest.raises(ShareWorkspaceTooNewError) as raised:
        write_share_files(
            str(agent_id), grants_write, "export SHARE_WORKSPACE_DOMAIN=x\n", caller, routes, ShareStateReader()
        )

    assert str(raised.value) == NEWER_WORKSPACE_SENTENCE
    assert workspace_route_requests(requests) == []
    assert caller.calls == []


# The share state reader, and writes that read the share state back

_FRIEND_GRANTS_TOML = render_grants_toml({"users": [], "emails": ["friend-6194@example.com"], "email_domains": []}, {})
_UPGRADED_GRANTS_TOML = render_grants_toml({"users": ["user-6194"], "emails": [], "email_domains": []}, {})
_GRANTEE_GRANTS_DOCUMENT = SharingGrantsDocument(
    workspace=SharingGrantList(emails=("friend-6194@example.com", "grantee-7302@example.com"))
)


def _grantee_write(replaced_document: AnyGrantsDocument | GrantsDocumentRead) -> GuardedGrantsWrite:
    return GuardedGrantsWrite(
        grants_write=ShareGrantsWrite(document=_GRANTEE_GRANTS_DOCUMENT, identities={}),
        replaced_document=replaced_document,
    )


def _workspace_file(workspace: WorkspaceDirectoryMngrCaller, relative_path: str) -> Path:
    return workspace.work_dir / relative_path


def _reads_waiting(reader: ShareStateReader, agent_address: str, count: int) -> bool:
    return poll_until(lambda: reader.count_reads_waiting(agent_address) == count, timeout=5.0, poll_interval=0.01)


def test_a_read_arriving_while_another_of_the_same_workspace_is_in_flight_shares_its_exec(tmp_path: Path) -> None:
    workspace = make_share_workspace(
        tmp_path / "ws", is_gateway_present=True, grants_toml_text=_FRIEND_GRANTS_TOML, share_env_text=None
    )
    reader = ShareStateReader()
    workspace.hold()
    states: queue.Queue[ShareAgentProbe] = queue.Queue()
    first = threading.Thread(target=lambda: states.put(reader.read("agent-1", workspace)), daemon=True)
    first.start()
    assert poll_until(lambda: len(workspace.calls) == 1, timeout=5.0, poll_interval=0.01)
    second = threading.Thread(target=lambda: states.put(reader.read("agent-1", workspace)), daemon=True)
    second.start()
    assert _reads_waiting(reader, "agent-1", 1)

    workspace.let_go()
    answers = [states.get(timeout=5.0), states.get(timeout=5.0)]

    assert len(workspace.calls) == 1
    assert answers[0] == answers[1]
    assert answers[0].grants_toml_text == _FRIEND_GRANTS_TOML
    known = reader.known_state("agent-1")
    assert known is not None and known.state == answers[0]


def test_a_read_arriving_after_a_write_started_never_shares_a_read_from_before_it(tmp_path: Path) -> None:
    workspace = make_share_workspace(
        tmp_path / "ws", is_gateway_present=True, grants_toml_text=_FRIEND_GRANTS_TOML, share_env_text=None
    )
    reader = ShareStateReader()
    workspace.hold()
    states: queue.Queue[ShareAgentProbe] = queue.Queue()
    first = threading.Thread(target=lambda: states.put(reader.read("agent-1", workspace)), daemon=True)
    first.start()
    assert poll_until(lambda: len(workspace.calls) == 1, timeout=5.0, poll_interval=0.01)

    with reader.writing("agent-1"):
        _workspace_file(workspace, "data/.secrets/share_grants.toml").write_text(_UPGRADED_GRANTS_TOML)
    second = threading.Thread(target=lambda: states.put(reader.read("agent-1", workspace)), daemon=True)
    second.start()
    assert poll_until(lambda: len(workspace.calls) == 2, timeout=5.0, poll_interval=0.01)
    workspace.let_go()
    answers = {states.get(timeout=5.0).grants_toml_text, states.get(timeout=5.0).grants_toml_text}

    # Both reads ran, and the one from before the write keeps nothing it read.
    assert answers == {_UPGRADED_GRANTS_TOML}
    known = reader.known_state("agent-1")
    assert known is not None and known.state.grants_toml_text == _UPGRADED_GRANTS_TOML


def test_a_read_that_waited_on_a_failed_one_fails_the_same_way_and_the_next_read_runs_its_own(
    tmp_path: Path,
) -> None:
    workspace = make_share_workspace(
        tmp_path / "ws", is_gateway_present=True, grants_toml_text=None, share_env_text=None
    )
    workspace.is_stopped = True
    reader = ShareStateReader()
    workspace.hold()
    errors: queue.Queue[str] = queue.Queue()

    def _read_and_report_failure() -> None:
        with pytest.raises(ShareStateUnreadError) as raised:
            reader.read("agent-1", workspace)
        errors.put(str(raised.value))

    first = threading.Thread(target=_read_and_report_failure, daemon=True)
    first.start()
    assert poll_until(lambda: len(workspace.calls) == 1, timeout=5.0, poll_interval=0.01)
    second = threading.Thread(target=_read_and_report_failure, daemon=True)
    second.start()
    assert _reads_waiting(reader, "agent-1", 1)
    workspace.let_go()
    messages = [errors.get(timeout=5.0), errors.get(timeout=5.0)]

    assert messages[0] == messages[1]
    assert messages[0].startswith("Could not read the share state of agent agent-1")
    assert reader.known_state("agent-1") is None
    workspace.is_stopped = False
    assert reader.read("agent-1", workspace).has_gateway is True
    assert len(workspace.calls) == 2


@pytest.mark.parametrize(
    ("grants_toml_text", "replaced_document", "expected_outcome", "expected_document"),
    [
        (_FRIEND_GRANTS_TOML, GrantsDocumentRead(grants_toml_text=_FRIEND_GRANTS_TOML), "WRITTEN", "grantee"),
        (_UPGRADED_GRANTS_TOML, GrantsDocumentRead(grants_toml_text=_FRIEND_GRANTS_TOML), "CHANGED", "upgraded"),
        (None, GrantsDocumentRead(grants_toml_text=None), "WRITTEN", "grantee"),
        ("", GrantsDocumentRead(grants_toml_text=None), "WRITTEN", "grantee"),
        (_FRIEND_GRANTS_TOML, GrantsDocumentRead(grants_toml_text=None), "CHANGED", "friend"),
        (_UPGRADED_GRANTS_TOML, AnyGrantsDocument(), "WRITTEN", "grantee"),
    ],
    ids=["unchanged", "upgraded-since", "none-still", "empty-counts-as-none", "one-appeared", "any"],
)
def test_a_guarded_grants_write_lands_only_over_the_document_it_was_made_against(
    tmp_path: Path,
    grants_toml_text: str | None,
    replaced_document: AnyGrantsDocument | GrantsDocumentRead,
    expected_outcome: str,
    expected_document: str,
) -> None:
    workspace = make_share_workspace(
        tmp_path / "ws", is_gateway_present=True, grants_toml_text=grants_toml_text, share_env_text=None
    )
    reader = ShareStateReader()

    written = write_share_files_then_read_share_state(
        "agent-1", _grantee_write(replaced_document), None, workspace, reader
    )

    document_by_name = {
        "grantee": render_grants_document_toml(_GRANTEE_GRANTS_DOCUMENT),
        "upgraded": _UPGRADED_GRANTS_TOML,
        "friend": _FRIEND_GRANTS_TOML,
    }
    assert written.grants_outcome == ShareFileWriteOutcome(expected_outcome)
    assert written.share_env_outcome is ShareFileWriteOutcome.UNTOUCHED
    assert (
        _workspace_file(workspace, "data/.secrets/share_grants.toml").read_text()
        == document_by_name[expected_document]
    )
    # One exec wrote and read back, and what it read back is what the workspace now holds.
    assert len(workspace.calls) == 1
    assert written.state.grants_toml_text == document_by_name[expected_document]
    known = reader.known_state("agent-1")
    assert known is not None and known.state == written.state


def test_a_grants_write_into_a_workspace_from_before_the_share_gateway_writes_nothing(tmp_path: Path) -> None:
    workspace = make_share_workspace(
        tmp_path / "ws", is_gateway_present=False, grants_toml_text=None, share_env_text=None
    )

    written = write_share_files_then_read_share_state(
        "agent-1",
        _grantee_write(AnyGrantsDocument()),
        "export SHARE_WORKSPACE_DOMAIN=x\n",
        workspace,
        ShareStateReader(),
    )

    assert written.state.has_gateway is False
    assert (written.grants_outcome, written.share_env_outcome) == (
        ShareFileWriteOutcome.UNTOUCHED,
        ShareFileWriteOutcome.UNTOUCHED,
    )
    assert not _workspace_file(workspace, "data/.secrets/share_grants.toml").exists()
    assert not _workspace_file(workspace, "data/.secrets/share.env").exists()


def test_share_env_lands_beside_a_document_the_guarded_seed_left_alone(tmp_path: Path) -> None:
    workspace = make_share_workspace(
        tmp_path / "ws", is_gateway_present=True, grants_toml_text=_FRIEND_GRANTS_TOML, share_env_text=None
    )
    seed = GuardedGrantsWrite(
        grants_write=ShareGrantsWrite(document=SharingGrantsDocument(), identities={}),
        replaced_document=GrantsDocumentRead(grants_toml_text=None),
    )

    written = write_share_files_then_read_share_state(
        "agent-1", seed, "export SHARE_WORKSPACE_DOMAIN=x\n", workspace, ShareStateReader()
    )

    assert written.grants_outcome is ShareFileWriteOutcome.CHANGED
    assert written.share_env_outcome is ShareFileWriteOutcome.WRITTEN
    assert written.state.has_share_env is True
    assert _workspace_file(workspace, "data/.secrets/share_grants.toml").read_text() == _FRIEND_GRANTS_TOML
    assert _workspace_file(workspace, "data/.secrets/share.env").read_text() == "export SHARE_WORKSPACE_DOMAIN=x\n"


def test_share_env_is_not_written_when_the_grants_beside_it_could_not_be(tmp_path: Path) -> None:
    workspace = make_share_workspace(
        tmp_path / "ws", is_gateway_present=True, grants_toml_text=None, share_env_text=None
    )
    # A file where the share files' directory belongs makes every write into it fail.
    secrets_directory = _workspace_file(workspace, "data/.secrets")
    secrets_directory.rmdir()
    secrets_directory.write_text("not a directory")

    written = write_share_files_then_read_share_state(
        "agent-1",
        _grantee_write(AnyGrantsDocument()),
        "export SHARE_WORKSPACE_DOMAIN=x\n",
        workspace,
        ShareStateReader(),
    )

    assert written.grants_outcome is ShareFileWriteOutcome.FAILED
    assert written.share_env_outcome is ShareFileWriteOutcome.FAILED
    assert written.failure_detail != ""
    assert secrets_directory.read_text() == "not a directory"


def test_a_write_that_reads_back_never_starts_a_stopped_workspace(tmp_path: Path) -> None:
    workspace = make_share_workspace(
        tmp_path / "ws", is_gateway_present=True, grants_toml_text=None, share_env_text=None
    )
    workspace.is_stopped = True
    reader = ShareStateReader()
    reader.remember("agent-1", ShareAgentProbe(has_gateway=True, has_share_env=False, grants_toml_text=None))

    with pytest.raises(ShareStateUnreadError):
        write_share_files_then_read_share_state(
            "agent-1", _grantee_write(AnyGrantsDocument()), None, workspace, reader
        )

    assert workspace.is_stopped is True
    assert not _workspace_file(workspace, "data/.secrets/share_grants.toml").exists()
    # A write whose outcome is not known leaves nothing known of the workspace.
    assert reader.known_state("agent-1") is None


def test_clearing_the_publication_keeps_the_grants_and_reads_back_what_is_left_in_one_exec(tmp_path: Path) -> None:
    workspace = make_share_workspace(
        tmp_path / "ws", is_gateway_present=True, grants_toml_text=_FRIEND_GRANTS_TOML, share_env_text="export X=1\n"
    )
    status_file = _workspace_file(workspace, "data/.state/share_gateway/status.json")
    status_file.parent.mkdir(parents=True)
    status_file.write_text('{"state": "up"}')
    reader = ShareStateReader()

    state = clear_share_publication_then_read_share_state("agent-1", workspace, reader)

    assert len(workspace.calls) == 1
    assert "--no-start" in workspace.calls[0]
    assert state == ShareAgentProbe(has_gateway=True, has_share_env=False, grants_toml_text=_FRIEND_GRANTS_TOML)
    assert not _workspace_file(workspace, "data/.secrets/share.env").exists()
    assert not status_file.exists()
    known = reader.known_state("agent-1")
    assert known is not None and known.state == state


def test_clearing_the_publication_of_a_workspace_that_cannot_be_reached_raises_as_a_read_does(tmp_path: Path) -> None:
    workspace = make_share_workspace(
        tmp_path / "ws", is_gateway_present=True, grants_toml_text=None, share_env_text="export X=1\n"
    )
    workspace.is_stopped = True

    with pytest.raises(ShareStateUnreadError):
        clear_share_publication_then_read_share_state("agent-1", workspace, ShareStateReader())

    assert _workspace_file(workspace, "data/.secrets/share.env").exists()


def test_a_known_state_is_aged_by_the_readers_clock(tmp_path: Path) -> None:
    now = [100.0]
    reader = ShareStateReader(clock=lambda: now[0])
    state = ShareAgentProbe(has_gateway=True, has_share_env=False, grants_toml_text=None)

    reader.remember("agent-1", state)
    now[0] = 160.5

    known = reader.known_state("agent-1")
    assert known is not None
    assert known.known_at == 100.0
    assert reader.clock() - known.known_at == 60.5


@_requires_flock
def test_a_guarded_grants_write_takes_the_lock_the_gateway_takes(tmp_path: Path) -> None:
    workspace = make_share_workspace(
        tmp_path / "ws", is_gateway_present=True, grants_toml_text=None, share_env_text=None
    )

    write_share_files_then_read_share_state(
        "agent-1", _grantee_write(GrantsDocumentRead(grants_toml_text=None)), None, workspace, ShareStateReader()
    )

    assert _workspace_file(workspace, "data/.secrets/share_grants.toml.lock").exists()
