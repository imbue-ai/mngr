import shlex
from pathlib import Path

import pytest

from imbue.mngr.agents.tui_utils import TUI_READY_TIMEOUT_SECONDS
from imbue.mngr.config.data_types import MngrContext
from imbue.mngr.errors import SendFailureKind
from imbue.mngr.errors import SendMessageError
from imbue.mngr.providers.local.instance import LocalProviderInstance
from imbue.mngr.utils.polling import wait_for
from imbue.mngr.utils.testing import cleanup_tmux_session
from imbue.mngr_claude.dialogs import ClaudeInputBlocker
from imbue.mngr_claude.dialogs import SHELL_MODE_FOOTER_TEXT
from imbue.mngr_claude.dialogs import is_pending_shell_command
from imbue.mngr_claude.dialogs import is_stranded_in_empty_shell_mode
from imbue.mngr_claude.plugin import DialogDetectedError
from imbue.mngr_claude.plugin import INPUT_PROMPT_GLYPH
from imbue.mngr_claude.plugin_test import make_claude_agent
from imbue.mngr_claude.testing import CapturedPanePlatform
from imbue.mngr_claude.testing import read_agent_list_capture

# The fake tmux sessions these tests drive just need to stay alive long enough
# for the assertions to run; the exact duration is irrelevant. A large value
# keeps the session from exiting mid-test (the ``finally`` blocks kill it).
_KEEP_ALIVE_SLEEP_SECONDS = 847601


@pytest.mark.acceptance
@pytest.mark.tmux
# Refusing an unrecognised pane is deliberately not instant: it first waits the readiness
# window for an input box to appear, since a pane that has not finished drawing looks exactly
# like one holding something unnameable. So this test spends that window before it can assert,
# and needs a budget longer than it.
@pytest.mark.timeout(TUI_READY_TIMEOUT_SECONDS + 30.0)
def test_send_message_raises_dialog_detected_when_dialog_visible(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """A dialog holding the pane refuses the send with an actionable error.

    The trust dialog has no class of its own: it is prevented at launch by
    ``auto_dismiss_dialogs_at_startup``. If one appears at send time anyway it is a surface
    mngr does not recognise, and refusing is the safe answer -- pressing keys at an
    unrecognised prompt is damage nobody can see.

    The refusal comes after the readiness window, not immediately: an unpainted pane is
    indistinguishable from an unrecognised one, so mngr waits to see whether an input box turns
    up before concluding that something is holding it.
    """
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    session_name = agent.session_name
    window_name = agent.mngr_ctx.config.tmux.primary_window_name

    try:
        # Name the primary window so it matches agent.tmux_target (which targets by name).
        agent.host.execute_idempotent_command(
            f"tmux new-session -d -s '{session_name}' -n '{window_name}' 'echo \"Yes, I trust this folder\"; sleep {_KEEP_ALIVE_SLEEP_SECONDS}'",
            timeout_seconds=5.0,
        )

        wait_for(
            lambda: agent._check_pane_contains(agent.tmux_target, "Yes, I trust this folder"),
            timeout=5.0,
            error_message="Dialog text not visible in pane",
        )

        with pytest.raises(DialogDetectedError, match="waiting on something in its terminal"):
            agent.send_message("hello")
    finally:
        cleanup_tmux_session(session_name)


@pytest.mark.acceptance
@pytest.mark.tmux
def test_send_message_does_not_raise_dialog_detected_when_no_dialog(
    local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """send_message should not raise DialogDetectedError when no dialog is present.

    The send will fail for other reasons (no real Claude Code process), but
    the important thing is that it gets past the dialog check.
    """
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    # Use a short confirmation window so the test does not block for 90s
    # polling for submission evidence that will never appear (no real Claude
    # process)
    agent.confirmation_timeout_seconds = 1.0
    session_name = agent.session_name
    window_name = agent.mngr_ctx.config.tmux.primary_window_name

    try:
        # The pane must contain the TUI-ready indicator, because send_message now waits for
        # readiness before pasting. Claude's readiness is the input-prompt glyph at the START of a
        # line (column 0); a bare pane without it would (correctly) block on that wait. Here we are
        # exercising the no-dialog path, so we echo a literal column-0 prompt line to stand in for a
        # ready Claude TUI. (The indicator itself is a compiled regex, not a literal, so it must not
        # be embedded into the pane text directly.)
        # Name the primary window so it matches agent.tmux_target (which targets by name).
        agent.host.execute_idempotent_command(
            f"tmux new-session -d -s '{session_name}' -n '{window_name}' 'echo \"{INPUT_PROMPT_GLYPH} Normal output here\"; sleep {_KEEP_ALIVE_SLEEP_SECONDS}'",
            timeout_seconds=5.0,
        )

        wait_for(
            lambda: agent._check_pane_contains(agent.tmux_target, "Normal output here"),
            timeout=5.0,
            error_message="Content not visible in pane",
        )

        # The dialog preflight must clear (no dialog is present), after which
        # send_message proceeds to the paste/submit phase. With no real Claude
        # process, that phase deterministically times out -- either the
        # paste wait ("Timeout waiting for pasted content to appear") or the
        # evidence-confirmation window ("Timeout waiting for message
        # submission evidence"). Both raise the
        # base SendMessageError with a "Timeout waiting for" reason, which a
        # DialogDetectedError ("A dialog is blocking the agent's input ...")
        # never contains. Matching that substring therefore proves the failure
        # came from the downstream send path, not the dialog gate or some
        # unrelated SendMessageError. We do NOT positively assert that "hello"
        # reached the pane: the keep-alive session runs a bare `sleep` with no
        # input handler, so whether the typed text echoes back is not reliable
        # enough to assert on here.
        with pytest.raises(SendMessageError, match="Timeout waiting for") as exc_info:
            agent.send_message("hello")
        assert not isinstance(exc_info.value, DialogDetectedError)
    finally:
        cleanup_tmux_session(session_name)


# Shell-mode pane bottoms as printf formats. In the first the dim run of the row above continues
# through the `!` row, so its glyph and hint are dim with no attribute change at the row boundary.
_STRANDED_SHELL_MODE_PRINTF_FORMAT = (
    r'\033[2m  ⎿  (No output)\n!\302\240\033[7mT\033[0;2mry "how do I log an error?"\033[0m\n  ! for shell mode\n'
)
_TYPED_SHELL_COMMAND_PRINTF_FORMAT = (
    r'\033[2m  ⎿  (No output)\033[0m\n!\302\240Try "how do I log an error?"\033[7m \033[0m\n  ! for shell mode\n'
)


@pytest.mark.tmux
@pytest.mark.parametrize(
    ("printf_format", "is_stranded_expected"),
    [(_STRANDED_SHELL_MODE_PRINTF_FORMAT, True), (_TYPED_SHELL_COMMAND_PRINTF_FORMAT, False)],
    ids=["stranded", "typed"],
)
def test_input_box_capture_tells_a_real_tmux_panes_hint_from_typed_text(
    local_provider: LocalProviderInstance,
    tmp_path: Path,
    temp_mngr_ctx: MngrContext,
    printf_format: str,
    is_stranded_expected: bool,
) -> None:
    """The hint-free capture reads tmux's own ``capture-pane -e`` output, attributes carried across rows included."""
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    session_name = agent.session_name
    window_name = agent.mngr_ctx.config.tmux.primary_window_name
    pane_command = f"printf {shlex.quote(printf_format)}; sleep {_KEEP_ALIVE_SLEEP_SECONDS}"

    try:
        agent.host.execute_idempotent_command(
            f"tmux new-session -d -s {shlex.quote(session_name)} -n {shlex.quote(window_name)} {shlex.quote(pane_command)}",
            timeout_seconds=5.0,
        )
        wait_for(
            lambda: agent._check_pane_contains(agent.tmux_target, SHELL_MODE_FOOTER_TEXT),
            timeout=5.0,
            error_message="Shell-mode footer not visible in pane",
        )

        content = agent._capture_input_box_pane_content(agent.tmux_target)

        assert content is not None
        assert is_stranded_in_empty_shell_mode(content) is is_stranded_expected
        assert is_pending_shell_command(content) is not is_stranded_expected
    finally:
        cleanup_tmux_session(session_name)


@pytest.mark.witnesses(
    "message-delivery.subagent-view-blocks",
    partial="drives a captured pane, not a live Claude; does not assert delivery resumes once the main conversation is back",
)
@pytest.mark.tmux
@pytest.mark.parametrize("platform", list(CapturedPanePlatform))
def test_send_refuses_a_subagent_conversation_on_screen_without_typing_into_it(
    platform: CapturedPanePlatform, local_provider: LocalProviderInstance, tmp_path: Path, temp_mngr_ctx: MngrContext
) -> None:
    """Claude sends what is typed to the conversation on screen, so a send with a subagent's open must type nothing."""
    agent, _ = make_claude_agent(local_provider, tmp_path, temp_mngr_ctx)
    session_name = agent.session_name
    window_name = agent.mngr_ctx.config.tmux.primary_window_name
    captured_pane_file = tmp_path / "subagent_view.ansi"
    captured_pane_file.write_text(read_agent_list_capture("subagent_view", platform, suffix=".ansi"))
    pane_command = f"cat {shlex.quote(str(captured_pane_file))}; sleep {_KEEP_ALIVE_SLEEP_SECONDS}"
    captured_lines = read_agent_list_capture("subagent_view", platform).split("\n")
    pane_width = max(len(line) for line in captured_lines)

    try:
        agent.host.execute_idempotent_command(
            f"tmux new-session -d -x {pane_width} -y {len(captured_lines) + 5} -s {shlex.quote(session_name)} -n {shlex.quote(window_name)} "
            f"{shlex.quote(pane_command)}",
            timeout_seconds=5.0,
        )
        wait_for(
            lambda: agent._check_pane_contains(agent.tmux_target, "general-purpose"),
            timeout=5.0,
            error_message="Agent list not visible in pane",
        )
        pane_before_send = agent._capture_input_box_pane_content(agent.tmux_target)

        with pytest.raises(DialogDetectedError, match="showing a subagent's conversation") as exc_info:
            agent.send_message("hello from the chat")

        assert exc_info.value.kind == SendFailureKind.INPUT_BLOCKED
        assert exc_info.value.blocked_by == ClaudeInputBlocker.SUBAGENT_CONVERSATION_IN_VIEW
        assert agent._capture_input_box_pane_content(agent.tmux_target) == pane_before_send
    finally:
        cleanup_tmux_session(session_name)
