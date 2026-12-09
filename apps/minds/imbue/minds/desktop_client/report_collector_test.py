import base64
import gzip
import io
import os
import stat
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Final

import pytest
from pydantic import TypeAdapter
from sentry_sdk.types import Event

from imbue.concurrency_group.concurrency_group import ConcurrencyGroup
from imbue.concurrency_group.event_utils import ShutdownEvent
from imbue.imbue_common.sentry.core import ErrorAttachmentsS3Uploader
from imbue.imbue_common.sentry.s3_uploader import UploadOutcome
from imbue.imbue_common.sentry.testing import capturing_sentry_client
from imbue.imbue_common.sentry.testing import recording_s3_bucket
from imbue.minds.desktop_client.auth import FileAuthStore
from imbue.minds.desktop_client.backend_resolver import BackendResolverInterface
from imbue.minds.desktop_client.backend_resolver import MngrCliBackendResolver
from imbue.minds.desktop_client.conftest import build_desktop_client_for_test
from imbue.minds.desktop_client.report_collector import _PendingReportCollection
from imbue.minds.desktop_client.report_collector import _collect_for_report
from imbue.minds.desktop_client.report_collector import _report_title
from imbue.minds.desktop_client.report_collector import _upload_collection_outcome
from imbue.minds.desktop_client.report_collector import _upload_until_it_lands
from imbue.minds.desktop_client.report_collector import build_bug_report
from imbue.minds.desktop_client.report_collector import collect_and_upload_report_attachments
from imbue.minds.desktop_client.report_collector import parse_attachment_flags
from imbue.minds.desktop_client.report_collector import submit_bug_report
from imbue.minds.desktop_client.session_store import MultiAccountSessionStore
from imbue.minds.desktop_client.state import DesktopClientState
from imbue.minds.desktop_client.state import get_state
from imbue.minds.desktop_client.testing import exec_json_envelope
from imbue.minds.desktop_client.testing import install_stub_mngr_on_path
from imbue.minds.desktop_client.testing import too_new_workspace_routes_client
from imbue.minds.desktop_client.testing import workspace_route_requests
from imbue.minds.desktop_client.workspace_diagnostics import STAGED_GATEWAY_TAIL_FILENAME
from imbue.minds.desktop_client.workspace_diagnostics import STAGED_ZIP_FILENAME
from imbue.minds.desktop_client.workspace_diagnostics import WorkspaceCollectionResult
from imbue.minds.desktop_client.workspace_routes import NEWER_WORKSPACE_SENTENCE
from imbue.mngr.interfaces.data_types import DiscoveredAgent
from imbue.mngr.primitives import AgentId

_REPORT_ADAPTER: Final[TypeAdapter[dict[str, Any]]] = TypeAdapter(dict[str, Any])


def _build(
    description: str = "something broke",
    include_app_diagnostics: bool = False,
    remote_access_requested: bool = False,
    workspace_agent_id: str | None = None,
    session_store: MultiAccountSessionStore | None = None,
    backend_resolver: BackendResolverInterface | None = None,
    data_dir: Path | None = None,
) -> dict:
    return build_bug_report(
        description=description,
        include_app_diagnostics=include_app_diagnostics,
        remote_access_requested=remote_access_requested,
        workspace_agent_id=workspace_agent_id,
        session_store=session_store,
        backend_resolver=backend_resolver,
        data_dir=data_dir,
    )


def _build_with_attachments(
    *,
    include_logs: bool,
    include_transcript: bool,
    collection_note: str | None,
) -> dict:
    """Build a minimal report that carries the workspace-attachment fields.

    Kept separate from ``_build`` so that ``_build`` keeps exercising what a caller gets when it passes
    none of them.
    """
    return build_bug_report(
        description="something broke",
        include_app_diagnostics=False,
        remote_access_requested=False,
        workspace_agent_id=None,
        session_store=None,
        backend_resolver=None,
        data_dir=None,
        include_logs=include_logs,
        include_transcript=include_transcript,
        collection_note=collection_note,
    )


def _submitted_bug_report(event: Event) -> dict[str, Any]:
    """The structured report as it reached Sentry.

    ``Event`` types its ``extra`` as a mapping of ``object``, so the report is validated back into a
    mapping rather than assumed to be one.
    """
    extra: Mapping[str, Any] = event["extra"]
    return _REPORT_ADAPTER.validate_python(extra["bug_report"])


def test_report_title_uses_trimmed_first_line() -> None:
    assert _report_title("  first line  \nsecond line", "") == "[bug report] first line"


def test_report_title_falls_back_when_empty() -> None:
    assert _report_title("   \n  ", "") == "[bug report] (no description)"


def test_build_bug_report_always_includes_basics_and_description() -> None:
    report = _build(description="boom")
    assert report["description"] == "boom"
    assert "minds_release_id" in report["basics"]
    assert "platform" in report["basics"]


def test_build_bug_report_records_remote_access_flag_only() -> None:
    report = _build(remote_access_requested=True)
    assert report["remote_access_requested"] is True


def test_build_bug_report_omits_app_diagnostics_unless_requested() -> None:
    assert "app_diagnostics" not in _build(include_app_diagnostics=False)


def test_build_bug_report_includes_app_diagnostics_when_requested(tmp_path: Path) -> None:
    report = _build(include_app_diagnostics=True, data_dir=tmp_path)
    diagnostics = report["app_diagnostics"]
    assert "system" in diagnostics
    assert "cpu_count" in diagnostics["system"]
    assert "disk" in diagnostics["system"]


def test_build_bug_report_includes_workspace_context_when_in_a_workspace() -> None:
    # Even without a backend resolver, the workspace section carries at least the agent id.
    report = _build(workspace_agent_id="agent-123")
    assert report["workspace"]["agent_id"] == "agent-123"


def test_build_bug_report_omits_workspace_when_not_in_a_workspace() -> None:
    # No workspace id -> the help flow was on a general screen, so there is no workspace section.
    assert "workspace" not in _build(workspace_agent_id=None)


def test_build_bug_report_defaults_to_no_note_and_nothing_requested() -> None:
    # A caller that does no workspace collection at all still produces the attachment fields, so a
    # report is never silently missing them.
    report = _build()
    assert report["collection_note"] is None
    assert report["logs_requested"] is False
    assert report["transcript_requested"] is False


def test_build_bug_report_records_the_collection_note() -> None:
    # The note is the only record of why there is no archive -- without it a report where collection
    # failed is indistinguishable from one where the user asked for nothing.
    report = _build_with_attachments(
        include_logs=True,
        include_transcript=True,
        collection_note="workspace collection timed out after 300s",
    )
    assert report["collection_note"] == "workspace collection timed out after 300s"


def test_build_bug_report_records_which_attachments_the_user_asked_for() -> None:
    # Requested-but-absent and never-requested are different bugs to chase, so what the user ticked is
    # recorded next to what collection produced.
    report = _build_with_attachments(include_logs=True, include_transcript=False, collection_note=None)
    assert report["logs_requested"] is True
    assert report["transcript_requested"] is False


def test_submit_bug_report_sends_the_collection_note_to_sentry() -> None:
    # The note only matters if it survives the submit: pin it on the event that actually leaves the app.
    with capturing_sentry_client() as captured_events:
        event_id = submit_bug_report(
            description="boom",
            include_app_diagnostics=False,
            include_logs=True,
            include_transcript=True,
            remote_access_requested=False,
            workspace_agent_id=None,
            session_store=None,
            backend_resolver=None,
            data_dir=None,
            logs_folder=None,
            collection_note="the workspace host is stopped, so its logs and chats were not collected",
        )

    assert event_id is not None
    assert len(captured_events) == 1
    report = _submitted_bug_report(captured_events[0])
    assert report["collection_note"] == "the workspace host is stopped, so its logs and chats were not collected"
    assert report["logs_requested"] is True
    assert report["transcript_requested"] is True


def test_parse_attachment_flags_defaults_to_included_when_the_fields_are_absent() -> None:
    # The form's boxes are checked by default, so an omitted field means "attach it" -- reading absence
    # as False would silently drop the attachments for every /api/v1 caller.
    assert parse_attachment_flags({}) == (True, True)


def test_parse_attachment_flags_reads_the_two_fields_independently() -> None:
    # Guards against the two flags being crossed: unticking logs must not unattach the transcript.
    assert parse_attachment_flags({"include_logs": False, "include_transcript": True}) == (False, True)
    assert parse_attachment_flags({"include_logs": True, "include_transcript": False}) == (True, False)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, False),
        # A form-encoded or hand-written body sends strings; "false" is the one that must not read as
        # truthy, which is exactly what a bare bool() would do.
        ("true", True),
        ("false", False),
        ("False", False),
        (" false ", False),
        ("0", False),
        ("no", False),
        ("off", False),
        ("", False),
        # Anything else present is taken at face value rather than rejected: a bug report is never
        # failed over a malformed checkbox.
        ("maybe", True),
        (1, True),
        (0, False),
        ([], False),
        (["x"], True),
        # An explicit JSON null is indistinguishable from a field that was never sent, so it lands on
        # the same checked-by-default answer.
        (None, True),
    ],
)
def test_parse_attachment_flags_reads_a_flag_value(value: Any, expected: bool) -> None:
    assert parse_attachment_flags({"include_logs": value, "include_transcript": value}) == (expected, expected)


_WORKSPACE_AGENT_ID: Final[str] = "agent-" + "0" * 31 + "7"


def _archive_bytes() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("logs/system_interface.log", "interface started\n")
    return buffer.getvalue()


def _install_collector_mngr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, archive: bytes) -> None:
    """A ``mngr`` first on PATH whose every exec answers with this archive, as the resident collector's line."""
    bin_dir = tmp_path / "fake-mngr-bin"
    bin_dir.mkdir()
    envelope = bin_dir / "envelope.json"
    envelope.write_text(exec_json_envelope(base64.b64encode(archive).decode("ascii") + "\n"), encoding="utf-8")
    install_stub_mngr_on_path(bin_dir, monkeypatch, f'cat "{envelope}"')


class _BrokenDiscoveryResolver(MngrCliBackendResolver):
    """A resolver whose placement lookup raises, standing in for anything unexpected inside a collection."""

    def find_sole_agent_instance(self, agent_id: AgentId) -> DiscoveredAgent | None:
        raise RuntimeError("discovery broke")


def _pending_collection(
    tmp_path: Path,
    concurrency_group: ConcurrencyGroup,
    backend_resolver: MngrCliBackendResolver,
) -> _PendingReportCollection:
    """A report's owed collection, its keys reserved in whatever bucket is recording."""
    uploader = ErrorAttachmentsS3Uploader()
    reservations = uploader.reserve_report_file_uploads(
        {"bug_report_workspace": ".zip", "bug_report_gateway_tail": ".log"}
    )
    _zip_uri, zip_key = reservations["bug_report_workspace"]
    _tail_uri, gateway_tail_key = reservations["bug_report_gateway_tail"]
    status_uri, status_key = uploader.reserve_text_upload("bug_report_attachment_status")
    state = DesktopClientState(
        auth_store=FileAuthStore(data_directory=tmp_path / "auth-state"),
        backend_resolver=backend_resolver,
        root_concurrency_group=concurrency_group,
    )
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    return _PendingReportCollection(
        state=state,
        workspace_agent_id=_WORKSPACE_AGENT_ID,
        include_logs=True,
        include_transcript=True,
        staging_dir=staging_dir,
        concurrency_group=concurrency_group,
        uploader=uploader,
        reserved_zip_key=zip_key,
        reserved_gateway_tail_key=gateway_tail_key,
        status_key=status_key,
        status_uri=status_uri,
    )


def test_an_archive_upload_that_fails_once_is_tried_again_until_it_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The event already named where the archive and the status document would be, so an upload
    dropped after one failure leaves the report with neither. The strand tries again until each
    one lands."""
    archive = _archive_bytes()
    _install_collector_mngr(tmp_path, monkeypatch, archive)

    with recording_s3_bucket(failing_uploads=1) as uploads:
        pending = _pending_collection(tmp_path, root_concurrency_group, MngrCliBackendResolver())
        collect_and_upload_report_attachments(pending=pending, event_id="event-1")

    assert [key for key, _ in uploads] == [pending.reserved_zip_key, pending.status_key]
    assert uploads[0][1] == archive
    assert "workspace archive: attached" in uploads[1][1].decode("utf-8")


def test_a_collection_that_raises_still_ends_with_a_status_document(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """The status document is what tells a reader whether the archive is coming at all; a
    collection that raised must not leave the report with nothing to say. The error still
    propagates, so the strand's own logging records its traceback."""
    with recording_s3_bucket() as uploads:
        pending = _pending_collection(tmp_path, root_concurrency_group, _BrokenDiscoveryResolver())
        with pytest.raises(RuntimeError, match="discovery broke"):
            collect_and_upload_report_attachments(pending=pending, event_id="event-2")

    assert [key for key, _ in uploads] == [pending.status_key]
    assert "workspace archive: not attached (workspace collection stopped on an unexpected error)" in uploads[0][
        1
    ].decode("utf-8")


def test_a_collection_with_no_bucket_to_upload_to_finishes_without_retrying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """With no bucket configured (a development build) every reserved uri is None and no upload can
    ever land, so the strand collects and stops rather than spending minutes retrying."""
    archive = _archive_bytes()
    _install_collector_mngr(tmp_path, monkeypatch, archive)
    pending = _pending_collection(tmp_path, root_concurrency_group, MngrCliBackendResolver())
    assert pending.status_uri is None

    collect_and_upload_report_attachments(pending=pending, event_id="event-3")

    assert (pending.staging_dir / STAGED_ZIP_FILENAME).read_bytes() == archive


def test_an_archive_that_cannot_be_read_still_ends_with_a_status_document(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A read error is raised rather than retried, and must not take the status document down with it."""
    if os.geteuid() == 0:
        pytest.skip("root reads a file whatever its mode, so no unreadable archive can be staged")
    with recording_s3_bucket() as uploads:
        pending = _pending_collection(tmp_path, root_concurrency_group, MngrCliBackendResolver())
        staged_zip = pending.staging_dir / STAGED_ZIP_FILENAME
        staged_zip.write_bytes(_archive_bytes())
        staged_zip.chmod(0)
        try:
            _upload_collection_outcome(
                WorkspaceCollectionResult(staged_zip_path=staged_zip), pending=pending, event_id="event-5"
            )
        finally:
            staged_zip.chmod(stat.S_IRUSR | stat.S_IWUSR)

    assert [key for key, _ in uploads] == [pending.status_key]
    assert "workspace archive: collected, but could not be uploaded" in uploads[0][1].decode("utf-8")


def _fail_while_the_app_quits(shutdown_event: ShutdownEvent, attempts: list[None]) -> UploadOutcome:
    attempts.append(None)
    shutdown_event.set()
    return UploadOutcome.RETRYABLE_FAILURE


def test_an_upload_still_failing_when_the_app_quits_is_given_up_rather_than_retried() -> None:
    """Retries run for minutes against an unreachable bucket; a quit must not wait them out."""
    shutdown_event = ShutdownEvent.build_root()
    attempts: list[None] = []

    outcome = _upload_until_it_lands(
        lambda: _fail_while_the_app_quits(shutdown_event, attempts),
        shutdown_event=shutdown_event,
        what="the workspace archive",
        event_id="event-4",
    )

    assert outcome == UploadOutcome.RETRYABLE_FAILURE
    assert len(attempts) == 1


class _QuitDuringBackoffShutdownEvent(ShutdownEvent):
    """A shutdown event the app sets while the strand is waiting out an upload's backoff."""

    def wait(self, timeout: float | None = None) -> bool:
        self.set()
        return True


def _fail_retryably(attempts: list[None]) -> UploadOutcome:
    attempts.append(None)
    return UploadOutcome.RETRYABLE_FAILURE


def test_a_quit_during_the_backoff_wait_makes_no_further_attempt() -> None:
    """The quit cuts the wait short; another attempt after it could sit out the network's
    timeouts against an unreachable bucket, holding up the quit all the same."""
    shutdown_event = _QuitDuringBackoffShutdownEvent.build_root()
    attempts: list[None] = []

    outcome = _upload_until_it_lands(
        lambda: _fail_retryably(attempts),
        shutdown_event=shutdown_event,
        what="the workspace archive",
        event_id="event-quit-in-backoff",
    )

    assert outcome == UploadOutcome.RETRYABLE_FAILURE
    assert len(attempts) == 1


def test_an_archive_upload_s3_refuses_is_not_retried_and_the_status_follows_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A refusal (a 403, an object too large) would only repeat, and retrying it would hold the
    status document back for the whole ten-minute window. It is given up at once, and the status
    says the archive was collected but not uploaded. Only the first upload is refused, so a retry
    would land the archive and show up among the uploads."""
    _install_collector_mngr(tmp_path, monkeypatch, _archive_bytes())

    with recording_s3_bucket(refused_uploads=1) as uploads:
        pending = _pending_collection(tmp_path, root_concurrency_group, MngrCliBackendResolver())
        collect_and_upload_report_attachments(pending=pending, event_id="event-refused")

    assert [key for key, _ in uploads] == [pending.status_key]
    assert "workspace archive: collected, but could not be uploaded" in uploads[0][1].decode("utf-8")


def test_the_gateway_tail_rides_the_report_it_was_collected_for(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    """A background report's event is captured before its collection runs, so the gateway tail the
    collection mirrors into the latchkey dir only rides later events. Staged with the archive, it is
    uploaded under this report's own reserved key, and the status says it arrived."""
    with recording_s3_bucket() as uploads:
        pending = _pending_collection(tmp_path, root_concurrency_group, MngrCliBackendResolver())
        archive = pending.staging_dir / STAGED_ZIP_FILENAME
        archive.write_bytes(_archive_bytes())
        tail = pending.staging_dir / STAGED_GATEWAY_TAIL_FILENAME
        tail.write_text("POST /v1/messages 200\n", encoding="utf-8")
        _upload_collection_outcome(
            WorkspaceCollectionResult(staged_zip_path=archive, staged_gateway_tail_path=tail),
            pending=pending,
            event_id="event-tail",
        )

    uploaded = dict(uploads)
    assert gzip.decompress(uploaded[pending.reserved_gateway_tail_key]) == b"POST /v1/messages 200\n"
    status = uploaded[pending.status_key].decode("utf-8")
    assert "workspace archive: attached" in status
    assert "latchkey gateway-log tail: attached" in status


def test_no_collector_is_run_in_a_workspace_that_is_too_new_and_the_report_carries_the_note_saying_so(
    tmp_path: Path, root_concurrency_group: ConcurrencyGroup
) -> None:
    requests, too_new_routes = too_new_workspace_routes_client()
    _client, app, _auth_store = build_desktop_client_for_test(
        tmp_path,
        is_authenticated=True,
        root_concurrency_group=root_concurrency_group,
        workspace_routes_client=too_new_routes,
    )
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()

    with app.app_context():
        result = _collect_for_report(
            get_state(),
            workspace_agent_id=str(AgentId.generate()),
            include_logs=True,
            include_transcript=True,
            staging_dir=staging_dir,
        )

    assert result == WorkspaceCollectionResult(note=NEWER_WORKSPACE_SENTENCE)
    assert list(staging_dir.iterdir()) == []
    assert workspace_route_requests(requests) == []
