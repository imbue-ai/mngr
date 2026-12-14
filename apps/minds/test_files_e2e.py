"""Files shows a file of each type its behaviors name, in a real workspace.

Witnesses ``apps/minds/behaviors/files/``, whose scenarios each name a file type a user can view or play in Files,
the app inside every workspace that files are opened in. The test creates a fresh local Docker workspace through the
real desktop app. For each type it writes a sample into the workspace's container, opens the file's view page in a
Files window, and waits until the page shows the content, not merely loads: a document's text or pages drawn, a
picture drawn, or a player that has loaded the recording or video. Each type is a subtest named for its scenario's
coordinate. A document has a function of its own, holding its sample and what shown means for it; pictures,
recordings and videos have one per kind, given a sample from ``test_only_assets/files_e2e/``.

It runs on release dispatches alone, in the minds-snapshot offload sandbox, which holds Electron, a browser and
Docker; ``release_e2e_run`` skips it on every other run. "Files: the file types it shows, and adding one" in
``apps/minds/docs/testing-overview.md`` says how to run it and how to add a file type.
"""

import base64
import re
import shlex
import time
from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from pathlib import PurePosixPath
from typing import Final
from urllib.parse import unquote
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from imbue.minds.bootstrap import mngr_prefix_for
from imbue.minds.desktop_client.e2e_workspace_runner import LeaveFirstRunProviderPageSignedOut
from imbue.minds.desktop_client.e2e_workspace_runner import create_workspace_via_electron
from imbue.minds.desktop_client.e2e_workspace_runner import descendant_frames
from imbue.minds.desktop_client.e2e_workspace_runner import find_free_port
from imbue.minds.testing import WORKSPACE_CONTAINER_ROOT
from imbue.minds.testing import exec_in_workspace_container
from imbue.minds.testing import prepare_electron_workspace_inputs
from imbue.minds.testing import remove_containers_named_with_prefix
from imbue.minds.testing import running_workspace_container_names
from imbue.mngr.utils.testing import get_short_random_string

# Files is stopped while no window shows it, so a view page's first draw includes starting the app.
_VIEW_TIMEOUT_SECONDS: Final[float] = 180.0
_VIEW_TIMEOUT_MS: Final[float] = _VIEW_TIMEOUT_SECONDS * 1000
_WORKSPACE_COMMAND_TIMEOUT_SECONDS: Final[int] = 120
# On the boot of its create a workspace registers Files only once its first page has been served
# (``oom_priority.first_page_hold`` in default-workspace-template), and the test leaves that page at once.
# ``workspace-layout open`` gives an app five seconds to be registered, so the test waits for Files first.
_FILES_REGISTRATION_TIMEOUT_SECONDS: Final[int] = 90
_WAIT_FOR_FILES_REGISTRATION_COMMAND: Final[str] = (
    f"for attempt in $(seq {_FILES_REGISTRATION_TIMEOUT_SECONDS}); do "
    "grep -Eqs '^name *= *\"files\"' data/.state/apps.toml && exit 0; sleep 1; "
    "done; "
    f"echo 'Files was not registered in data/.state/apps.toml within {_FILES_REGISTRATION_TIMEOUT_SECONDS}s' >&2; "
    "exit 1"
)
_FRAME_EVENTS_PAUSE_MS: Final[float] = 500.0
# Outside the workspace's checkout, so its tree stays clean.
_SAMPLES_IN_WORKSPACE: Final[PurePosixPath] = PurePosixPath("/var/tmp/files-viewing-e2e")
# At the repository root, so neither the desktop app nor the public mirror carries them (its README says why).
_SAMPLE_FILES: Final[Path] = Path(__file__).resolve().parents[2] / "test_only_assets" / "files_e2e"
# The workspace's shell mints window ids as ``win-<hex>``.
_WINDOW_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"win-[0-9a-f]+")
_WHERE_A_VIEWER_IS_BUILT: Final[str] = (
    "'Files: the file types it shows, and adding one' in apps/minds/docs/testing-overview.md says where a file type "
    "gets its viewer."
)

_RunInWorkspace = Callable[[str], str]


# What the sample PDF says. It goes into a PDF string as written, so it holds no parenthesis or backslash.
_PDF_TEXT: Final[str] = "Files viewing sample"
# Whether more than ``minimum`` pixels of the first page are inked (drawn darker than the paper): a blank page has none.
_PAGE_ONE_IS_INKED_JS: Final[str] = """(minimum) => {
    const canvas = document.querySelector('.page[data-page-number="1"] canvas');
    if (canvas === null || canvas.width === 0) return false;
    const pixels = canvas.getContext("2d").getImageData(0, 0, canvas.width, canvas.height).data;
    let inked = 0;
    for (let at = 0; at < pixels.length; at += 4) if (pixels[at + 3] > 0 && pixels[at] < 200) inked += 1;
    return inked > minimum;
}"""
_PAGE_ONE_INKED_MIN_PIXELS: Final[int] = 1000
_PAGE_ONE_TEXT_INCLUDES_JS: Final[str] = """(text) => {
    const layer = document.querySelector('.page[data-page-number="1"] .textLayer');
    return layer !== null && layer.textContent.includes(text);
}"""


def _view_a_pdf(run: _RunInWorkspace, workspace: Frame) -> None:
    """A PDF's view page draws its first page, inked, with the page's text in its text layer."""
    with _viewing_file(
        run, workspace, _SAMPLES_IN_WORKSPACE / "report.pdf", _single_page_pdf(_PDF_TEXT)
    ) as files_page:
        viewer = _viewer_frame(files_page, "iframe.files-pdf-frame")
        viewer.wait_for_function(_PAGE_ONE_IS_INKED_JS, arg=_PAGE_ONE_INKED_MIN_PIXELS, timeout=_VIEW_TIMEOUT_MS)
        viewer.wait_for_function(_PAGE_ONE_TEXT_INCLUDES_JS, arg=_PDF_TEXT, timeout=_VIEW_TIMEOUT_MS)


def _single_page_pdf(text: str) -> bytes:
    """A one-page PDF saying ``text`` in Helvetica above a blue bar."""
    drawing = f"BT /F1 24 Tf 72 700 Td ({text}) Tj ET\n0.2 0.4 0.8 rg 72 600 300 60 re f\n".encode()
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >>"
        b" /Contents 5 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(drawing) + drawing + b"\nendstream",
    )
    document = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(document))
        document += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(document)
    document += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        document += b"%010d 00000 n \n" % offset
    document += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(document)


_MARKDOWN_HEADING: Final[str] = "Files viewing sample"
_MARKDOWN_BOLD: Final[str] = "bold words"
_MARKDOWN: Final[str] = f"# {_MARKDOWN_HEADING}\n\nA paragraph with **{_MARKDOWN_BOLD}** in it.\n"
_MARKDOWN_IS_FORMATTED_JS: Final[str] = """([heading, bold]) => {
    const article = document.querySelector("article.markdown-body");
    if (article === null) return false;
    const drawnHeading = article.querySelector("h1");
    const drawnBold = article.querySelector("strong");
    return drawnHeading !== null && drawnHeading.textContent === heading
        && drawnBold !== null && drawnBold.textContent === bold;
}"""


def _view_a_markdown_file(run: _RunInWorkspace, workspace: Frame) -> None:
    """A Markdown file's view page draws its markup formatted: the heading as a heading, the bold words in bold."""
    with _viewing_file(run, workspace, _SAMPLES_IN_WORKSPACE / "notes.md", _MARKDOWN.encode()) as files_page:
        viewer = _viewer_frame(files_page, "iframe.files-markdown-frame")
        viewer.wait_for_function(
            _MARKDOWN_IS_FORMATTED_JS, arg=[_MARKDOWN_HEADING, _MARKDOWN_BOLD], timeout=_VIEW_TIMEOUT_MS
        )


_PLAIN_TEXT: Final[str] = "A line of plain text, shown as it is written."
_TEXT_IS_SHOWN_JS: Final[str] = """(text) => {
    const editor = document.querySelector("textarea.files-editor");
    return editor !== null && editor.value.includes(text);
}"""


def _view_a_plain_text_file(run: _RunInWorkspace, workspace: Frame) -> None:
    """A plain text file's view page shows its text, in an editor the view page only reads."""
    with _viewing_file(run, workspace, _SAMPLES_IN_WORKSPACE / "notes.txt", f"{_PLAIN_TEXT}\n".encode()) as files_page:
        files_page.wait_for_function(_TEXT_IS_SHOWN_JS, arg=_PLAIN_TEXT, timeout=_VIEW_TIMEOUT_MS)


_PICTURE_IS_DRAWN_JS: Final[str] = """() => {
    const picture = document.querySelector("img.files-file-image");
    return picture !== null && picture.complete && picture.naturalWidth > 0;
}"""


def _view_a_picture(run: _RunInWorkspace, workspace: Frame, sample: str) -> None:
    """A picture's view page draws it: the page's image has decoded the file, so it has a width."""
    with _viewing_file(run, workspace, _SAMPLES_IN_WORKSPACE / sample, _sample_file(sample)) as files_page:
        files_page.wait_for_function(_PICTURE_IS_DRAWN_JS, timeout=_VIEW_TIMEOUT_MS)


# What the page's audio player has made of its file: "ready" once it knows the recording's length, the media error
# when it cannot read the file, and null until one or the other.
_RECORDING_STATE_JS: Final[str] = """() => {
    const player = document.querySelector("audio");
    if (player === null) return null;
    if (player.error !== null) return `media error ${player.error.code}: ${player.error.message}`;
    const isReady = player.readyState >= HTMLMediaElement.HAVE_METADATA && Number.isFinite(player.duration)
        && player.duration > 0;
    return isReady ? "ready" : null;
}"""


def _play_a_recording(run: _RunInWorkspace, workspace: Frame, sample: str) -> None:
    """An audio file's view page shows a player that has loaded the recording, ready to play it."""
    with _viewing_file(run, workspace, _SAMPLES_IN_WORKSPACE / sample, _sample_file(sample)) as files_page:
        state = files_page.wait_for_function(_RECORDING_STATE_JS, timeout=_VIEW_TIMEOUT_MS).json_value()
        assert state == "ready", f"The player on {sample}'s view page could not load it: {state}"


# What the page's video player has made of its file: "ready" once it knows the video's size, the media error when it
# cannot read the file, and null until one or the other.
_VIDEO_STATE_JS: Final[str] = """() => {
    const player = document.querySelector("video");
    if (player === null) return null;
    if (player.error !== null) return `media error ${player.error.code}: ${player.error.message}`;
    return player.readyState >= HTMLMediaElement.HAVE_METADATA && player.videoWidth > 0 ? "ready" : null;
}"""


def _play_a_video(run: _RunInWorkspace, workspace: Frame, sample: str) -> None:
    """A video file's view page shows a player that has loaded the video, ready to play it."""
    with _viewing_file(run, workspace, _SAMPLES_IN_WORKSPACE / sample, _sample_file(sample)) as files_page:
        state = files_page.wait_for_function(_VIDEO_STATE_JS, timeout=_VIEW_TIMEOUT_MS).json_value()
        assert state == "ready", f"The player on {sample}'s view page could not load it: {state}"


def _sample_file(name: str) -> bytes:
    return (_SAMPLE_FILES / name).read_bytes()


def _run_in_container(container_name: str) -> _RunInWorkspace:
    """Commands in the checkout of the workspace on this computer, run in its container; one that fails fails the
    test."""

    def run(command: str) -> str:
        finished = exec_in_workspace_container(
            container_name, f"cd {WORKSPACE_CONTAINER_ROOT} && {command}", timeout=_WORKSPACE_COMMAND_TIMEOUT_SECONDS
        )
        assert finished.returncode == 0, (
            f"`{command[:200]}` exited {finished.returncode} in {container_name}: {finished.stderr[-2000:]}"
        )
        return finished.stdout

    return run


@contextmanager
def _viewing_file(
    run: _RunInWorkspace, workspace: Frame, path: PurePosixPath, content: bytes
) -> Generator[Frame, None, None]:
    """Write ``content`` to ``path`` in the workspace, open the file's view page in a Files window, and yield the Files
    page once the desktop frames it. The window is closed afterwards.

    A wait inside that times out fails the test with what the page showed instead.
    """
    run(_write_file_command(path, content))
    window_id = _parse_opened_window_id(run(_open_view_page_command(path)))
    try:
        files_page = _wait_for_view_page(workspace, path)
        try:
            yield files_page
        except PlaywrightTimeoutError as error:
            pytest.fail(
                f"Files did not draw {path.name} on its view page ({error.message}); the page showed "
                f"{_describe_page(files_page)}. {_WHERE_A_VIEWER_IS_BUILT}"
            )
    finally:
        run(_close_window_command(window_id))


def _write_file_command(path: PurePosixPath, content: bytes) -> str:
    """The shell command that writes ``content`` to ``path``, making its folder first, carried as base64 so no
    quoting can bend it."""
    encoded = base64.b64encode(content).decode()
    return (
        f"mkdir -p {shlex.quote(str(path.parent))} && "
        f"printf '%s' {shlex.quote(encoded)} | base64 -d > {shlex.quote(str(path))}"
    )


def _open_view_page_command(path: PurePosixPath) -> str:
    """The shell command that opens ``path``'s view page in a Files window, printing the window's id."""
    return f"uv run --no-sync workspace-layout open files --path {shlex.quote(f'{path}?view')}"


def _close_window_command(window_id: str) -> str:
    return f"uv run --no-sync workspace-layout close {shlex.quote(window_id)}"


def _parse_opened_window_id(stdout: str) -> str:
    """The id of the window ``workspace-layout open`` opened: the last line it printed."""
    lines = [line.strip() for line in stdout.splitlines() if line.strip() != ""]
    window_id = lines[-1] if lines else ""
    assert _WINDOW_ID_PATTERN.fullmatch(window_id) is not None, (
        f"workspace-layout open printed no window id: {stdout[-400:]!r}"
    )
    return window_id


def _wait_for_view_page(workspace: Frame, path: PurePosixPath) -> Frame:
    """The Files page that shows ``path``'s view page, once the workspace's desktop frames it."""
    deadline = time.monotonic() + _VIEW_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        files_page = next((frame for frame in descendant_frames(workspace) if _is_view_page_of(frame.url, path)), None)
        if files_page is not None:
            return files_page
        # Lets Playwright take in the frames the desktop made since the last look.
        workspace.wait_for_timeout(_FRAME_EVENTS_PAUSE_MS)
    framed = [frame.url for frame in descendant_frames(workspace)]
    pytest.fail(
        f"The desktop framed no view page of {path} within {_VIEW_TIMEOUT_SECONDS:.0f}s; its frames are at {framed}"
    )


def _is_view_page_of(url: str, path: PurePosixPath) -> bool:
    """Whether ``url`` is the view page of the file at ``path``, on whatever origin Files is served from."""
    parts = urlsplit(url)
    return unquote(parts.path) == str(path) and parts.query == "view"


def _viewer_frame(files_page: Frame, selector: str) -> Frame:
    """The document in the Files page's viewer frame ``selector``, once the page has made it."""
    handle = files_page.wait_for_selector(selector, state="attached", timeout=_VIEW_TIMEOUT_MS)
    viewer = None if handle is None else handle.content_frame()
    assert viewer is not None, f"The Files page at {files_page.url} made no document in its {selector}"
    return viewer


def _describe_page(files_page: Frame) -> str:
    """The Files page's URL and the start of its text."""
    try:
        text = files_page.evaluate("() => (document.body ? document.body.innerText : '').slice(0, 400)")
    except PlaywrightError as error:
        text = f"<unreadable: {error}>"
    return f"url={files_page.url} text={text!r}"


@pytest.mark.witnesses("files.view-pdf")
@pytest.mark.witnesses("files.view-markdown")
@pytest.mark.witnesses("files.view-plain-text")
@pytest.mark.witnesses("files.view-png")
@pytest.mark.witnesses("files.view-jpeg")
@pytest.mark.witnesses("files.view-gif")
@pytest.mark.witnesses("files.view-webp")
@pytest.mark.witnesses("files.view-avif")
@pytest.mark.witnesses("files.view-bmp")
@pytest.mark.witnesses("files.view-ico")
@pytest.mark.witnesses("files.view-svg")
@pytest.mark.witnesses("files.view-mp3")
@pytest.mark.witnesses("files.view-wav")
@pytest.mark.witnesses("files.view-ogg")
@pytest.mark.witnesses("files.view-m4a")
@pytest.mark.witnesses("files.view-aac")
@pytest.mark.witnesses("files.view-opus")
@pytest.mark.witnesses("files.view-flac")
@pytest.mark.witnesses("files.view-mp4")
@pytest.mark.witnesses("files.view-m4v")
@pytest.mark.witnesses("files.view-mov")
@pytest.mark.witnesses("files.view-webm")
@pytest.mark.witnesses("files.view-mkv")
@pytest.mark.minds_snapshot_resume
@pytest.mark.docker
@pytest.mark.rsync
@pytest.mark.timeout(1700, func_only=False)
def test_files_shows_a_file_of_each_type_its_behaviors_name(
    subtests: pytest.Subtests,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    xvfb_display: str,
    snapshot_sandbox_dockerd: None,
    release_e2e_run: None,
) -> None:
    root_name = f"minds-ci-e2e{get_short_random_string()}"
    default_workspace_template_path, host_config_root = prepare_electron_workspace_inputs(
        tmp_path, monkeypatch, root_name
    )
    container_name_prefix = mngr_prefix_for(root_name)

    def view_a_file_of_each_type(workspace: Frame) -> None:
        container_names = running_workspace_container_names(container_name_prefix)
        assert len(container_names) == 1, f"Expected one running workspace container: {container_names}"
        run = _run_in_container(container_names[0])
        run(_WAIT_FOR_FILES_REGISTRATION_COMMAND)

        with subtests.test(msg="files.view-pdf"):
            _view_a_pdf(run, workspace)
        with subtests.test(msg="files.view-markdown"):
            _view_a_markdown_file(run, workspace)
        with subtests.test(msg="files.view-plain-text"):
            _view_a_plain_text_file(run, workspace)

        with subtests.test(msg="files.view-png"):
            _view_a_picture(run, workspace, "picture.png")
        with subtests.test(msg="files.view-jpeg"):
            _view_a_picture(run, workspace, "photo.jpg")
            _view_a_picture(run, workspace, "photo.jpeg")
        with subtests.test(msg="files.view-gif"):
            _view_a_picture(run, workspace, "animation.gif")
        with subtests.test(msg="files.view-webp"):
            _view_a_picture(run, workspace, "picture.webp")
        with subtests.test(msg="files.view-avif"):
            _view_a_picture(run, workspace, "picture.avif")
        with subtests.test(msg="files.view-bmp"):
            _view_a_picture(run, workspace, "picture.bmp")
        with subtests.test(msg="files.view-ico"):
            _view_a_picture(run, workspace, "icon.ico")
        with subtests.test(msg="files.view-svg"):
            _view_a_picture(run, workspace, "drawing.svg")

        with subtests.test(msg="files.view-mp3"):
            _play_a_recording(run, workspace, "tone.mp3")
        with subtests.test(msg="files.view-wav"):
            _play_a_recording(run, workspace, "tone.wav")
        with subtests.test(msg="files.view-ogg"):
            _play_a_recording(run, workspace, "tone.ogg")
        with subtests.test(msg="files.view-m4a"):
            _play_a_recording(run, workspace, "tone.m4a")
        with subtests.test(msg="files.view-aac"):
            _play_a_recording(run, workspace, "tone.aac")
        with subtests.test(msg="files.view-opus"):
            _play_a_recording(run, workspace, "tone.opus")
        with subtests.test(msg="files.view-flac"):
            _play_a_recording(run, workspace, "tone.flac")

        with subtests.test(msg="files.view-mp4"):
            _play_a_video(run, workspace, "clip.mp4")
        with subtests.test(msg="files.view-m4v"):
            _play_a_video(run, workspace, "clip.m4v")
        with subtests.test(msg="files.view-mov"):
            _play_a_video(run, workspace, "clip.mov")
        with subtests.test(msg="files.view-webm"):
            _play_a_video(run, workspace, "clip.webm")
        with subtests.test(msg="files.view-mkv"):
            _play_a_video(run, workspace, "clip.mkv")

    try:
        create_workspace_via_electron(
            default_workspace_template_path,
            f"files-{get_short_random_string()}",
            find_free_port(),
            host_config_dir=host_config_root,
            on_workspace_ready=view_a_file_of_each_type,
            first_run_provider_choice=LeaveFirstRunProviderPageSignedOut(),
        )
    finally:
        remove_containers_named_with_prefix(container_name_prefix)
