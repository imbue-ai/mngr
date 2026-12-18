"""Unit tests for the claude dialog registry. Canned panes only -- no tmux, no agent."""

from __future__ import annotations

import importlib.resources
import re
from pathlib import Path

import pytest

from imbue.mngr import resources as mngr_resources
from imbue.mngr_claude.dialogs import ALL_KNOWN_AND_UNKNOWN_DIALOGS
from imbue.mngr_claude.dialogs import ALL_KNOWN_DIALOGS
from imbue.mngr_claude.dialogs import Answerable
from imbue.mngr_claude.dialogs import BypassPermissionsWarning
from imbue.mngr_claude.dialogs import CLAUDE_CODE_VERSION
from imbue.mngr_claude.dialogs import ClaudeInputBlocker
from imbue.mngr_claude.dialogs import DIALOGS
from imbue.mngr_claude.dialogs import DialogBlocked
from imbue.mngr_claude.dialogs import EffortSwitchWarning
from imbue.mngr_claude.dialogs import EmptyShellMode
from imbue.mngr_claude.dialogs import GenericBenign
from imbue.mngr_claude.dialogs import INPUT_PROMPT_GLYPH
from imbue.mngr_claude.dialogs import LspPluginInstall
from imbue.mngr_claude.dialogs import MatchesPattern
from imbue.mngr_claude.dialogs import ModelSwitchWarning
from imbue.mngr_claude.dialogs import PendingShellCommand
from imbue.mngr_claude.dialogs import PluginInstall
from imbue.mngr_claude.dialogs import SELECTABLE_NICKNAMES
from imbue.mngr_claude.dialogs import SHELL_MODE_FOOTER_TEXT
from imbue.mngr_claude.dialogs import SelfClearing
from imbue.mngr_claude.dialogs import StatusWindow
from imbue.mngr_claude.dialogs import SubagentConversationInView
from imbue.mngr_claude.dialogs import Unrecognized
from imbue.mngr_claude.dialogs import classify
from imbue.mngr_claude.dialogs import cycle_to_option
from imbue.mngr_claude.dialogs import deal_with_dialogs
from imbue.mngr_claude.dialogs import describe_unrecognized_pane
from imbue.mngr_claude.dialogs import get_input_row
from imbue.mngr_claude.dialogs import get_pane_text_without_input_row_hints
from imbue.mngr_claude.dialogs import is_nonbenign_answer_allowed
from imbue.mngr_claude.dialogs import is_option_highlighted
from imbue.mngr_claude.dialogs import is_pending_shell_command
from imbue.mngr_claude.dialogs import is_restored_compact_command
from imbue.mngr_claude.dialogs import is_stranded_in_empty_shell_mode
from imbue.mngr_claude.testing import BYPASS_PERMISSIONS_WARNING_PANE
from imbue.mngr_claude.testing import CapturedPanePlatform
from imbue.mngr_claude.testing import STYLED_EMPTY_SHELL_ROW_WITH_TRY_HINT
from imbue.mngr_claude.testing import STYLED_TYPED_SHELL_ROW_READING_LIKE_THE_HINT
from imbue.mngr_claude.testing import build_styled_shell_mode_pane
from imbue.mngr_claude.testing import read_agent_list_capture

_IDLE_PANE = "some assistant output\n\n❯ \n  ? for shortcuts\n"

_THEME_PANE = (
    " Choose the text style that looks best with your terminal\n"
    "\n"
    "   1. Auto (match terminal)\n"
    " ❯ 2. Dark mode\n"
    "   3. Light mode\n"
    "\n"
    " Enter to select · Esc to cancel\n"
)

_MODEL_SWITCH_PANE = (
    " Switch model?\n"
    "\n"
    " This conversation is cached for the current model. Switching to\n"
    " Opus 4.5 means the full history gets re-read on your next message.\n"
    "\n"
    " ❯ 1. Yes, switch to Opus 4.5\n"
    "   2. No\n"
)

_USAGE_LIMIT_PANE = (
    " Usage limit\n\n ❯ 1. Continue with usage credits\n   2. Stop and wait for limit to reset\n   3. Buy more\n"
)

_SHELL_PENDING_PANE = "! ls -la\n\n ! for shell mode\n"
_SHELL_EMPTY_PANE = "! \n\n ! for shell mode\n"

# Shell-mode input rows verbatim from `capture-pane -e` captures of the claude build
# `CLAUDE_CODE_VERSION` names.
# An empty box while a message is queued.
_EMPTY_ROW_WITH_QUEUED_HINT = "\x1b[38;5;246m!\xa0\x1b[7m\x1b[39mP\x1b[0;2mress up to edit queued messages\x1b[0m"
# An empty box under the native terminal cursor (`CLAUDE_CODE_NATIVE_CURSOR=1`): no reverse cell.
_EMPTY_ROW_WITH_HINT_UNDER_NATIVE_CURSOR = (
    '!\xa0\x1b[2m\x1b[39mTry\x1b[0m \x1b[2m"fix\x1b[0m \x1b[2mlint\x1b[0m \x1b[2merrors"\x1b[0m'
)
# A human typed `ls -la` and moved the caret to the start: a reverse cell first, like a hint.
_TYPED_ROW_WITH_CARET_AT_START = "!\xa0\x1b[7m\x1b[39ml\x1b[0ms -la"
# A human typed `l` and moved the caret onto it: a reverse cell with nothing dim after it.
_TYPED_ROW_OF_ONE_CHARACTER_UNDER_THE_CARET = "!\xa0\x1b[7m\x1b[39ml\x1b[0m"
# A human typed `ec`, and Claude offers `echo hello-from-cph` from shell history as ghost text.
_TYPED_ROW_WITH_GHOST_TEXT = "!\xa0\x1b[39mec\x1b[7mh\x1b[0;2mo hello-from-cph\x1b[0m"


class FakePane:
    """A scripted pane. `frames` are returned in order by capture(); the last repeats."""

    def __init__(self, frames: list[str], accepts: frozenset[str] = frozenset()) -> None:
        self._frames = frames
        self._accepted = accepts
        self.keys: list[str] = []

    def capture(self) -> str:
        frame = self._frames[0]
        if len(self._frames) > 1:
            self._frames = self._frames[1:]
        return frame

    def press_enter(self) -> None:
        self.keys.append("Enter")

    def press_key(self, key: str) -> None:
        self.keys.append(key)

    def press_down(self) -> None:
        self.keys.append("Down")

    def accepts(self, nickname: str) -> bool:
        return nickname in self._accepted


# classify


def test_idle_pane_has_no_dialog() -> None:
    assert classify(_IDLE_PANE) is None


def test_theme_dialog_is_generic_benign() -> None:
    """The theme dialog has no rule line above its options, so only the footer finds it."""
    assert isinstance(classify(_THEME_PANE), GenericBenign)


def test_model_switch_beats_generic_benign() -> None:
    """Ordering is load-bearing: a switch warning carrying an Esc footer must NOT be Escaped."""
    pane = _MODEL_SWITCH_PANE + " Enter to select · Esc to cancel\n"
    assert isinstance(classify(pane), ModelSwitchWarning)


def test_effort_switch_is_its_own_class() -> None:
    pane = _MODEL_SWITCH_PANE.replace("current model", "current effort level")
    assert isinstance(classify(pane), EffortSwitchWarning)


def test_model_switch_matches_across_wrapped_lines() -> None:
    """capture-pane emits one line per screen row, so the pattern must not need one line."""
    assert isinstance(classify(_MODEL_SWITCH_PANE), ModelSwitchWarning)


def test_missing_prompt_with_no_match_is_unrecognized() -> None:
    assert isinstance(classify(" Something we have never seen\n\n ❯ 1. Do it\n"), Unrecognized)


def test_shell_mode_goes_through_the_same_loop() -> None:
    """Shell mode holds the input like a dialog, so it is dealt with like one."""
    assert isinstance(classify(_SHELL_PENDING_PANE), PendingShellCommand)
    assert isinstance(classify(_SHELL_EMPTY_PANE), EmptyShellMode)
    assert is_pending_shell_command(_SHELL_PENDING_PANE)
    assert is_stranded_in_empty_shell_mode(_SHELL_EMPTY_PANE)


@pytest.mark.parametrize(
    "styled_input_row",
    [STYLED_EMPTY_SHELL_ROW_WITH_TRY_HINT, _EMPTY_ROW_WITH_QUEUED_HINT, _EMPTY_ROW_WITH_HINT_UNDER_NATIVE_CURSOR],
    ids=["try-hint", "queued-hint", "native-cursor"],
)
def test_empty_shell_mode_is_seen_through_its_hint(styled_input_row: str) -> None:
    pane = get_pane_text_without_input_row_hints(build_styled_shell_mode_pane(styled_input_row))
    assert is_stranded_in_empty_shell_mode(pane)
    assert isinstance(classify(pane), EmptyShellMode)


@pytest.mark.parametrize(
    "styled_input_row",
    [
        STYLED_TYPED_SHELL_ROW_READING_LIKE_THE_HINT,
        _TYPED_ROW_WITH_CARET_AT_START,
        _TYPED_ROW_OF_ONE_CHARACTER_UNDER_THE_CARET,
        _TYPED_ROW_WITH_GHOST_TEXT,
    ],
    ids=["reads-like-the-hint", "caret-at-start", "one-character-under-the-caret", "ghost-text"],
)
def test_typed_shell_command_stays_pending_whatever_it_reads_like(styled_input_row: str) -> None:
    pane = get_pane_text_without_input_row_hints(build_styled_shell_mode_pane(styled_input_row))
    assert is_pending_shell_command(pane)
    assert isinstance(classify(pane), PendingShellCommand)


def test_hint_without_styling_reads_as_typed_text() -> None:
    """Under NO_COLOR Claude draws the hint without dim, so it reads as a typed command."""
    no_colour_empty_row = '!\xa0\x1b[7mT\x1b[0mry "edit <filepath> to..."'
    pane = get_pane_text_without_input_row_hints(build_styled_shell_mode_pane(no_colour_empty_row))
    assert isinstance(classify(pane), PendingShellCommand)


def test_get_pane_text_without_input_row_hints_keeps_typed_text_and_drops_ghost_text() -> None:
    assert (
        get_input_row(get_pane_text_without_input_row_hints(build_styled_shell_mode_pane(_TYPED_ROW_WITH_GHOST_TEXT)))
        == "!\xa0ec"
    )


def test_get_pane_text_without_input_row_hints_reads_the_rest_of_the_pane_as_plain_text() -> None:
    dim_transcript_row = "\x1b[2m  ⎿  (No output)\x1b[0m"
    styled_pane = dim_transcript_row + "\n" + build_styled_shell_mode_pane(STYLED_EMPTY_SHELL_ROW_WITH_TRY_HINT)
    assert get_pane_text_without_input_row_hints(styled_pane) == "\n".join(
        ("  ⎿  (No output)", "─" * 40, "!\xa0", "─" * 40, "  ! for shell mode")
    )


def test_get_pane_text_without_input_row_hints_keeps_an_input_glyph_drawn_dim() -> None:
    """The glyph is what makes the row the input row, so a dim one is kept."""
    empty_row_with_dim_glyph = '\x1b[2m❯\xa0\x1b[0m\x1b[7mT\x1b[0;2mry "fix lint errors"\x1b[0m'
    pane = get_pane_text_without_input_row_hints(empty_row_with_dim_glyph)
    assert get_input_row(pane) == "❯"
    assert classify(pane) is None


def test_get_pane_text_without_input_row_hints_leaves_an_unstyled_pane_unchanged() -> None:
    assert get_pane_text_without_input_row_hints(_SHELL_PENDING_PANE) == _SHELL_PENDING_PANE.rstrip()


def test_empty_shell_mode_backspaces_out() -> None:
    """Self-clearing, but with BSpace rather than Escape -- the only difference."""
    pane = FakePane([_SHELL_EMPTY_PANE])
    dialog = classify(_SHELL_EMPTY_PANE)
    assert dialog is not None
    dialog.deal_with(pane)
    assert pane.keys == ["BSpace"]


def test_pending_shell_command_refuses() -> None:
    """A human's half-typed command is theirs; mngr says so rather than submitting it."""
    pane = FakePane([_SHELL_PENDING_PANE])
    with pytest.raises(DialogBlocked) as excinfo:
        PendingShellCommand().deal_with(pane)
    assert "Enter in its terminal to run it" in excinfo.value.message
    assert pane.keys == []


# behaviour


def test_benign_dialog_presses_escape() -> None:
    pane = FakePane([_THEME_PANE])
    dialog = classify(_THEME_PANE)
    assert dialog is not None
    dialog.deal_with(pane)
    assert pane.keys == ["Escape"]


def test_deal_with_dialogs_returns_the_screen_left_once_the_dialog_is_gone() -> None:
    """The send reuses this capture for its readiness check, so it must be the cleared screen, not the dialog."""
    pane = FakePane([_THEME_PANE, _IDLE_PANE])
    assert deal_with_dialogs(pane) == _IDLE_PANE
    assert pane.keys == ["Escape"]


# A subagent's conversation on screen


_SUBAGENT_VIEW_SCREEN_NAMES = ("subagent_view", "subagent_view_cursor_on_subagent", "subagent_view_cursor_on_main")
_MAIN_VIEW_SCREEN_NAMES = ("main_view", "main_view_cursor_on_main", "main_view_cursor_on_subagent")


@pytest.mark.parametrize(
    ("screen_name", "platform"),
    [
        *((screen_name, platform) for screen_name in _SUBAGENT_VIEW_SCREEN_NAMES for platform in CapturedPanePlatform),
        ("subagent_view_main_busy", CapturedPanePlatform.MACOS),
    ],
)
def test_a_subagent_conversation_on_screen_refuses_the_send_without_pressing_a_key(
    screen_name: str, platform: CapturedPanePlatform
) -> None:
    """Even with every dialog opted into, a key pressed there would act on the subagent."""
    pane = FakePane(
        [read_agent_list_capture(screen_name, platform)], accepts=frozenset({ALL_KNOWN_AND_UNKNOWN_DIALOGS})
    )

    with pytest.raises(DialogBlocked) as exc_info:
        deal_with_dialogs(pane)

    assert exc_info.value.nickname == SubagentConversationInView().get_nickname()
    assert exc_info.value.blocker == ClaudeInputBlocker.SUBAGENT_CONVERSATION_IN_VIEW
    assert pane.keys == []


@pytest.mark.parametrize("platform", list(CapturedPanePlatform))
def test_a_subagent_conversation_is_recognised_through_the_styled_capture_a_send_reads(
    platform: CapturedPanePlatform,
) -> None:
    pane_content = get_pane_text_without_input_row_hints(
        read_agent_list_capture("subagent_view", platform, suffix=".ansi")
    )

    assert isinstance(classify(pane_content), SubagentConversationInView)


@pytest.mark.parametrize("platform", list(CapturedPanePlatform))
@pytest.mark.parametrize("screen_name", _MAIN_VIEW_SCREEN_NAMES)
def test_the_main_conversation_on_screen_takes_a_send_at_its_input_row(
    screen_name: str, platform: CapturedPanePlatform
) -> None:
    """The agent list's cursor row starts with the prompt glyph too, and must not be read as the input row."""
    pane_content = read_agent_list_capture(screen_name, platform)

    assert classify(pane_content) is None
    input_row = get_input_row(pane_content)
    assert input_row is not None and input_row.strip() == INPUT_PROMPT_GLYPH


def test_the_agent_list_cursor_row_alone_is_not_an_input_box() -> None:
    lines = read_agent_list_capture("main_view_cursor_on_main", CapturedPanePlatform.MACOS).split("\n")
    pane_content = "\n".join(line for line in lines if line != f"{INPUT_PROMPT_GLYPH}\xa0")

    assert isinstance(classify(pane_content), Unrecognized)


def test_agent_list_rows_quoted_in_the_transcript_are_not_read_as_the_agent_list() -> None:
    pane_content = (
        "The panel looked like this:\n  ◯ main\n  ⏺ general-purpose  Waiter\n"
        "────────\n❯\xa0\n────────\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
    )

    assert classify(pane_content) is None


_UNKNOWN_SELECTOR_PANE = " Choose a theme\n\n ❯ 1. Dark mode\n   2. Light mode\n"
_UNKNOWN_SELECTOR_MOVED = " Choose a theme\n\n   1. Dark mode\n ❯ 2. Light mode\n"


def test_unrecognized_refuses_when_not_opted_in() -> None:
    """The default. Nothing is pressed at a surface nobody has named."""
    pane = FakePane([_UNKNOWN_SELECTOR_PANE])
    with pytest.raises(DialogBlocked):
        Unrecognized().deal_with(pane)
    assert pane.keys == []


def test_unrecognized_presses_one_when_opted_in() -> None:
    pane = FakePane([_UNKNOWN_SELECTOR_PANE], accepts=frozenset({"Unrecognized"}))
    Unrecognized().deal_with(pane)
    assert pane.keys == ["1"]


def test_unrecognized_refuses_without_a_selector_even_when_opted_in() -> None:
    """A digit is only an answer where there are numbered options.

    Without this the "1" would be typed as text into whatever holds the input -- and since the
    caller loops, it would be typed once per pass.
    """
    pane = FakePane([_IDLE_PANE], accepts=frozenset({"Unrecognized"}))
    with pytest.raises(DialogBlocked):
        Unrecognized().deal_with(pane)
    assert pane.keys == []


def test_unrecognized_refuses_when_pressing_one_changes_nothing() -> None:
    """Pressing is not succeeding: an unchanged pane still refuses the send."""
    pane = FakePane([_UNKNOWN_SELECTOR_PANE, _UNKNOWN_SELECTOR_PANE], accepts=frozenset({"Unrecognized"}))
    with pytest.raises(DialogBlocked) as excinfo:
        deal_with_dialogs(pane)
    assert excinfo.value.nickname == "Unrecognized"
    assert pane.keys == ["1"]


def test_unrecognized_refuses_after_the_pass_budget() -> None:
    """A surface that keeps changing but never clears is given up on, not pressed forever."""
    # Two captures per pass: the loop's own, then deal_with's selector check. The loop's
    # captures must differ from one another or the no-progress guard ends it early instead.
    frames = [_UNKNOWN_SELECTOR_PANE, _UNKNOWN_SELECTOR_PANE, _UNKNOWN_SELECTOR_MOVED, _UNKNOWN_SELECTOR_MOVED] * 2
    pane = FakePane(frames, accepts=frozenset({"Unrecognized"}))
    with pytest.raises(DialogBlocked):
        deal_with_dialogs(pane)
    assert pane.keys == ["1", "1", "1", "1"]


# Captured from claude 2.1.307 under --dangerously-skip-permissions. Its first option approves
# the rm, so if this ever stops matching a named class it falls to Unrecognized, whose "1"
# would run the command the prompt exists to stop.
_DANGEROUS_RM_PROMPT_PANE = (
    "⏺ Recursively delete /tmp/target\n"
    '  ⎿  $ rm -rf "$(echo /tmp/target)"\n'
    "────────────────────────────────────────\n"
    " Bash command\n"
    " Recursively delete /tmp/target\n"
    "╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌\n"
    ' rm -rf "$(echo /tmp/target)"\n'
    "╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌\n"
    " │ Dangerous rm operation on statically-unresolvable target: command substitution output\n"
    " ⚠ Claude Code will automatically deny this request in 1:56, to avoid blocking progress on an unattended session\n"
    " Do you want to proceed?\n"
    " ❯ 1. Yes\n"
    "   2. No\n"
    " Esc to cancel · Tab to amend\n"
)


def test_dangerous_rm_prompt_is_denied_even_when_unknown_dialogs_are_answered() -> None:
    pane = FakePane([_DANGEROUS_RM_PROMPT_PANE, _IDLE_PANE], accepts=frozenset({"Unrecognized"}))
    deal_with_dialogs(pane)
    assert pane.keys == ["Escape"]


@pytest.mark.parametrize(
    ("pane", "highlighted_option"),
    [
        (BYPASS_PERMISSIONS_WARNING_PANE, "No, exit"),
        (
            BYPASS_PERMISSIONS_WARNING_PANE.replace(
                "  ❯ No, exit\n    Yes, I accept", "    No, exit\n  ❯ Yes, I accept"
            ),
            "Yes, I accept",
        ),
    ],
    ids=["highlight-on-exit", "highlight-on-accept"],
)
def test_bypass_permissions_warning_is_refused_without_a_keypress(pane: str, highlighted_option: str) -> None:
    assert f"  ❯ {highlighted_option}\n" in pane
    fake_pane = FakePane([pane], accepts=frozenset({BypassPermissionsWarning().get_nickname(), "Unrecognized"}))
    with pytest.raises(DialogBlocked) as excinfo:
        deal_with_dialogs(fake_pane)
    assert excinfo.value.nickname == BypassPermissionsWarning().get_nickname()
    assert fake_pane.keys == []


def test_unknown_token_grants_only_unknown_and_known_token_never_does() -> None:
    assert is_nonbenign_answer_allowed("Unrecognized", (ALL_KNOWN_AND_UNKNOWN_DIALOGS,)) is True
    assert is_nonbenign_answer_allowed("Unrecognized", (ALL_KNOWN_DIALOGS,)) is False
    # Naming it literally does not opt in: guessing has to be asked for by the token.
    assert is_nonbenign_answer_allowed("Unrecognized", ("Unrecognized",)) is False
    # The broader token still covers everything the narrower one did.
    assert is_nonbenign_answer_allowed("Model switch warning", (ALL_KNOWN_AND_UNKNOWN_DIALOGS,)) is True


def test_accept_refuses_when_not_opted_in() -> None:
    pane = FakePane([_MODEL_SWITCH_PANE])
    with pytest.raises(DialogBlocked) as excinfo:
        ModelSwitchWarning().deal_with(pane)
    assert excinfo.value.nickname == "Model switch warning"
    assert pane.keys == []


def test_accept_presses_enter_when_already_on_the_option() -> None:
    pane = FakePane([_MODEL_SWITCH_PANE], accepts=frozenset({"Model switch warning"}))
    ModelSwitchWarning().deal_with(pane)
    assert pane.keys == ["Enter"]


def test_accept_cycles_onto_its_option_first() -> None:
    """The highlight starts on 'Continue with usage credits' -- pressing Enter there buys credits."""
    moved = _USAGE_LIMIT_PANE.replace(" ❯ 1. Continue", "   1. Continue").replace(
        "   2. Stop and wait", " ❯ 2. Stop and wait"
    )
    pane = FakePane([_USAGE_LIMIT_PANE, moved], accepts=frozenset({"Usage limit reached"}))
    dialog = classify(_USAGE_LIMIT_PANE)
    assert dialog is not None
    dialog.deal_with(pane)
    assert pane.keys == ["Down", "Enter"]


def test_accept_refuses_when_its_option_never_appears() -> None:
    """A stale label must degrade to a clean error, never to Enter on the wrong row."""
    pane = FakePane(
        [_USAGE_LIMIT_PANE.replace("Stop and wait for limit to reset", "Something else")],
        accepts=frozenset({"Usage limit reached"}),
    )
    with pytest.raises(DialogBlocked):
        DIALOGS[2].deal_with(pane)
    assert "Enter" not in pane.keys


def _plugin_offer_pane(header_lines: tuple[str, ...], options: tuple[str, ...], highlighted_idx: int) -> str:
    option_lines = [
        f" {'❯' if idx == highlighted_idx else ' '} {idx + 1}. {option}" for idx, option in enumerate(options)
    ]
    return "\n".join((*header_lines, *option_lines)) + "\n"


# Both plugin offers laid out from their components in the 2.1.331 source: title, intro, identity
# rows, warning, question, then the options in the order the component lists them. Neither is a
# live capture -- each needs a marketplace plugin to recommend.
_LSP_OFFER_HEADER = (
    " LSP plugin recommendation",
    "",
    " LSP provides code intelligence like go-to-definition and error checking",
    " Plugin: pyright-lsp",
    " Marketplace: claude-plugins-official",
    " Triggered by: .py files",
    "",
    " Plugins can run code on your computer, with access to your files and shell.",
    " Install this LSP plugin?",
)
_LSP_OFFER_OPTIONS = ("Yes, install", "Not now", "Never for this plugin", "Disable all LSP recommendations")
_PLUGIN_OFFER_HEADER = (
    " Plugin recommendation",
    "",
    " The /deploy command suggests installing a plugin.",
    " Plugin: deploy-tools",
    " Marketplace: claude-plugins-official",
    "",
    " Plugins can run code on your computer, with access to your files and shell.",
    " Would you like to install it?",
)
_PLUGIN_OFFER_OPTIONS = ("Yes, install", "No", "No, and don't show plugin installation hints again")


def test_lsp_plugin_offer_is_declined_without_changing_settings() -> None:
    frames = [_plugin_offer_pane(_LSP_OFFER_HEADER, _LSP_OFFER_OPTIONS, idx) for idx in (0, 0, 1)] + [_IDLE_PANE]
    pane = FakePane(frames, accepts=frozenset({"LSP plugin install"}))
    assert isinstance(classify(frames[0]), LspPluginInstall)
    deal_with_dialogs(pane)
    assert pane.keys == ["Down", "Enter"]


def test_plugin_offer_is_declined_on_no_from_its_first_option() -> None:
    """The offer opens on "Yes, install"; one Down reaches the plain "No", which is answered."""
    frames = [_plugin_offer_pane(_PLUGIN_OFFER_HEADER, _PLUGIN_OFFER_OPTIONS, idx) for idx in (0, 0, 1)] + [_IDLE_PANE]
    pane = FakePane(frames, accepts=frozenset({"Plugin install", "Unrecognized"}))
    assert isinstance(classify(frames[0]), PluginInstall)
    deal_with_dialogs(pane)
    assert pane.keys == ["Down", "Enter"]


def test_plugin_offer_is_not_answered_on_its_longer_sibling() -> None:
    """The highlight sits on "No, and don't show plugin installation hints again", which begins with "No".

    Answering there would switch plugin hints off for good. The offer stops at its last row, so
    Down leaves the highlight there; the walk refuses rather than pressing Enter. Unknown-dialog
    answering is on too, because this offer's first option installs.
    """
    frames = [_plugin_offer_pane(_PLUGIN_OFFER_HEADER, _PLUGIN_OFFER_OPTIONS, 2)]
    pane = FakePane(frames, accepts=frozenset({"Plugin install", "Unrecognized"}))
    assert isinstance(classify(frames[0]), PluginInstall)
    with pytest.raises(DialogBlocked):
        deal_with_dialogs(pane)
    assert "Enter" not in pane.keys


# option predicate


def test_is_option_highlighted_reads_only_the_arrow_row() -> None:
    assert is_option_highlighted(_USAGE_LIMIT_PANE, "Continue with usage credits")
    assert not is_option_highlighted(_USAGE_LIMIT_PANE, "Buy more")


def test_is_option_highlighted_ignores_the_column_zero_prompt() -> None:
    """The input prompt is the same glyph; only the INDENTED form is a selector row."""
    assert not is_option_highlighted("❯ 1. not a selector\n", "not a selector")


def test_cycle_refuses_without_moving_when_the_option_is_absent() -> None:
    """Refusing must not leave the user's selector parked on an arbitrary row."""
    pane = FakePane([_USAGE_LIMIT_PANE])
    assert cycle_to_option(pane, "nonexistent option", max_steps=3) is False
    assert pane.keys == []


def test_cycle_gives_up_after_max_steps() -> None:
    """The option is on screen but the highlight never reaches it -- bounded, not a hang."""
    # The highlight never moves off "Continue with usage credits".
    pane = FakePane([_USAGE_LIMIT_PANE])
    assert cycle_to_option(pane, "Buy more", max_steps=3) is False
    assert pane.keys == ["Down", "Down", "Down"]


# registry invariants


def test_generic_benign_is_tried_last() -> None:
    """It matches a footer many named dialogs also carry, so it must not pre-empt them."""
    assert isinstance(DIALOGS[-1], GenericBenign)


def test_only_accept_dialogs_are_selectable() -> None:
    assert SELECTABLE_NICKNAMES == {d.get_nickname() for d in DIALOGS if isinstance(d, Answerable)}
    assert not any(isinstance(d, SelfClearing) and d.get_nickname() in SELECTABLE_NICKNAMES for d in DIALOGS)


def test_every_dialog_has_a_distinct_nickname() -> None:
    nicknames = [d.get_nickname() for d in DIALOGS]
    assert len(nicknames) == len(set(nicknames))


def test_every_accept_dialog_names_an_option() -> None:
    """None may fall back to the highlighted row -- that is what the user may have moved."""
    for dialog in DIALOGS:
        if isinstance(dialog, Answerable):
            assert dialog.get_option_label(), dialog.get_nickname()


def test_benign_dialogs_have_no_message() -> None:
    """They never raise, so a message would be dead text that could drift into being wrong."""
    for dialog in DIALOGS:
        if isinstance(dialog, SelfClearing):
            assert dialog.get_message() == ""


def test_messages_do_not_leak_config_names() -> None:
    """The modal is for the user, not the operator."""
    for dialog in (*DIALOGS, Unrecognized()):
        assert "sensibly_deal_with_dialogs" not in dialog.get_message()
        assert "sensibly_deal_with_dialogs" not in dialog.get_startup_message()


def test_startup_messages_never_send_the_user_to_the_agents_terminal() -> None:
    """A newly created agent that stops on a startup dialog is removed, so there is no terminal to go to."""
    for dialog in (*DIALOGS, Unrecognized()):
        assert "terminal" not in dialog.get_startup_message()


def test_bypass_permissions_warning_at_startup_says_how_to_accept_it_before_retrying() -> None:
    startup_message = BypassPermissionsWarning().get_startup_message()
    assert "claude --dangerously-skip-permissions" in startup_message
    assert "Yes, I accept" in startup_message


# regressions


def test_transcript_quoting_a_footer_is_not_a_dialog() -> None:
    """An ordinary turn whose output contains "esc to cancel" must not be Escaped.

    The pane carries the real bottom chrome claude draws around its input box. That is what
    puts the quote outside the footer region: the benign catch-all reads only the last few
    non-blank lines, and when the box is drawn those lines are the chrome, never transcript.
    """
    pane = (
        "assistant: press esc to cancel, it said\n"
        "\n"
        "────────────────────────────\n"
        "❯ \n"
        "────────────────────────────\n"
        "  ? for shortcuts\n"
    )
    assert classify(pane) is None


def test_a_reply_asking_whether_to_install_something_is_not_the_plugin_offer() -> None:
    """The plugin offer's question is a sentence an agent's own reply often ends with."""
    pane = (
        "assistant: ripgrep is not installed. Would you like to install it?\n"
        "\n"
        "────────────────────────────\n"
        "❯ \n"
        "────────────────────────────\n"
        "  ? for shortcuts\n"
    )
    assert classify(pane) is None


@pytest.mark.parametrize(
    "pane",
    [
        (
            "assistant: Yes, I accept that trade-off.\n"
            "\n"
            "────────────────────────────\n"
            "❯ \n"
            "────────────────────────────\n"
            "  ? for shortcuts\n"
        ),
        (
            "assistant: Shall I go ahead?\n"
            "\n"
            "────────────────────────────\n"
            "❯ Yes, I accept\n"
            "────────────────────────────\n"
            "  ? for shortcuts\n"
        ),
        (
            "assistant: Shall I go ahead?\n"
            "\n"
            "────────────────────────────\n"
            "❯ Go ahead.\n"
            "  Yes, I accept\n"
            "────────────────────────────\n"
            "  ? for shortcuts\n"
        ),
    ],
    ids=["in-a-reply", "in-a-draft", "on-a-draft-continuation-row"],
)
def test_yes_i_accept_in_a_reply_or_a_draft_is_not_the_bypass_permissions_warning(pane: str) -> None:
    assert classify(pane) is None


@pytest.mark.parametrize(
    "pane",
    [
        (" Do you accept the proposed plan?\n\n ❯ 1. Yes, I accept\n   2. No\n\n Enter to select · Esc to cancel\n"),
        (
            " Submit feedback\n"
            "\n"
            " Describe the issue:\n"
            "   Yes, I accept that this is a bug.\n"
            "\n"
            " Enter to submit · Esc to cancel\n"
        ),
    ],
    ids=["a-numbered-option", "a-sentence-on-a-dialog-row"],
)
def test_yes_i_accept_on_another_dialogs_row_is_not_the_bypass_permissions_warning(pane: str) -> None:
    assert isinstance(classify(pane), GenericBenign)


def test_dialog_is_found_with_the_users_own_turns_echoed_above_it() -> None:
    """Claude echoes every past user turn with the prompt glyph at column 0, so a whole-pane
    search for that glyph reports "the input box is here" in any conversation with history.
    """
    pane = "\n".join(
        ["❯ /theme", "  ⎿  Theme set to dark", "❯ alr", "  ⎿  ok"]
        + [
            "   Settings  Status   Config   Usage   Stats",
            "   ╭──────────╮",
            "   │ ⌕ Search settings…",
            "   ╰──────────╯",
        ]
        + [f"     Some setting {index}                    true" for index in range(18)]
        + ["   Enter/Space to change · / to search · Esc to close"]
    )
    assert isinstance(classify(pane), StatusWindow)


def test_short_dialog_is_found_with_a_turn_echoed_inside_the_input_region() -> None:
    """A dialog need not be taller than the input region.

    The `/model` switch confirmation is about seven lines, so the echo of the user's own
    `/model` turn falls INSIDE the region, directly above it. This is why the catalogue is
    walked before the input box is looked for -- asking about the box first reads that echo
    as a live prompt and misses the confirmation.
    """
    pane = "❯ /model opus\n" + _MODEL_SWITCH_PANE
    assert isinstance(classify(pane), ModelSwitchWarning)


def test_status_window_does_not_match_words_on_separate_lines() -> None:
    """The tab strip is one row, so its separator must not span newlines.

    `\\s` would, letting five bare words in a list or a --help dump match. This class is
    self-clearing, so that false positive costs a real Escape on a live turn.
    """
    pane = "Settings\nStatus\nConfig\nUsage\nStats\n────────\n❯ \n────────\n  ? for shortcuts\n"
    assert classify(pane) is None


_SHELL_HISTORY = ["❯ earlier message", "  ⎿  replied", "❯ another one", "  ⎿  replied"]


def test_shell_mode_is_found_with_a_turn_echoed_close_above_it() -> None:
    """Shell mode is recognised by the input ROW, not by whether a prompt glyph is nearby.

    In a short conversation the echo of a past user turn sits within the input region, so
    "there is a prompt line nearby" is true even while shell mode holds the input. Keying off
    that would leave the send to walk into shell mode exactly as it did before this change --
    the same defect, just needing a shorter conversation to reach.
    """
    pending = "\n".join(
        _SHELL_HISTORY + ["────────────", "!grep -r TODO .", "────────────", "  ! for shell mode · ? for shortcuts"]
    )
    assert isinstance(classify(pending), PendingShellCommand)

    strand = "\n".join(_SHELL_HISTORY + ["────────────", "!", "────────────", "  ! for shell mode · ? for shortcuts"])
    assert isinstance(classify(strand), EmptyShellMode)


def test_delivery_recovers_once_the_shell_command_is_resolved() -> None:
    """The second half of the pending-shell-command behaviour: refusal must not be sticky."""
    resolved = "\n".join(
        _SHELL_HISTORY + ["  ⎿  (cancelled)", "────────────", "❯ ", "────────────", "  ? for shortcuts"]
    )
    assert classify(resolved) is None


def test_shell_mode_is_not_claimed_from_transcript_text() -> None:
    """A conversation that merely discusses shell mode must not classify as shell mode.

    The shell entries are checked before the dialog surfaces, so a whole-pane search for the
    footer text would claim shell mode for a pane holding a settings window instead -- and
    refuse the send with an error naming a command that does not exist.
    """
    pane = "\n".join(
        ["❯ how does ! for shell mode work?", "  ⎿  explained"]
        + ["   Settings  Status   Config   Usage   Stats"]
        + [f"     Some setting {index}   true" for index in range(10)]
        + ["   Enter/Space to change · / to search · Esc to close"]
    )
    assert isinstance(classify(pane), StatusWindow)


def test_generic_benign_is_case_insensitive() -> None:
    """claude ships lowercase variants too -- 14 "esc to cancel", 3 "esc to close"."""
    assert isinstance(classify(" a dialog\n\n ❯ 1. ok\n\n esc to cancel\n"), GenericBenign)


def test_switch_warning_matches_when_the_row_wraps() -> None:
    """capture-pane emits one line per screen row, so the sentence arrives split."""
    wrapped = " This conversation is cached for the current\n model. Switching to Opus\n\n ❯ 1. Yes, switch to Opus\n"
    assert isinstance(classify(wrapped), ModelSwitchWarning)


def test_status_window_does_not_match_scattered_words() -> None:
    """The tab strip is one row; matching across lines fires on unrelated transcript."""
    scattered = " Settings are here\n Status: ok\n Config loaded\n Usage high\n Stats shown\n\n ❯ 1. go\n"
    assert not isinstance(classify(scattered), StatusWindow)


def test_option_highlight_reads_the_last_arrow_row() -> None:
    """A stale selector scrolled above the live one must not be read as the highlight."""
    pane = " ❯ 1. Stale row\n ...\n ❯ 1. Live row\n"
    assert is_option_highlighted(pane, "Live row")
    assert not is_option_highlighted(pane, "Stale row")


# drift

# These guards are a snapshot check against ONE claude build, so they look for that build by
# name rather than for whichever claude is on PATH. claude.ai/install.sh -- the mngr Dockerfile
# offload CI runs in, the workspace image, a developer laptop -- keeps every build it installs
# under ~/.local/share/claude/versions, so that path is tried first. An npm global install's
# layout encodes no version, so one there is only a fallback, taken to be the pinned build.
_INSTALL_SH_CLAUDE_BINARY = Path.home() / ".local" / "share" / "claude" / "versions" / CLAUDE_CODE_VERSION
_NPM_CLAUDE_BINARY = Path("/usr/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe")


def _find_pinned_claude_binary() -> Path | None:
    """The installed claude build this file was written against, or None when it is not installed."""
    for candidate in (_INSTALL_SH_CLAUDE_BINARY, _NPM_CLAUDE_BINARY):
        if candidate.is_file():
            return candidate
    return None


_CLAUDE_BINARY = _find_pinned_claude_binary()
_SKIP_REASON = f"no claude {CLAUDE_CODE_VERSION} binary installed"

# Patterns whose text claude assembles at runtime from fragments, so no single literal
# appears in the binary. The switch warnings interpolate the model/effort name mid-sentence
# ("...for the current ", oPm, ". Switching to ", X, ...) and the status tab strip is laid
# out per tab. Covered by the live-agent release tests instead.
_ASSEMBLED_AT_RUNTIME = frozenset({"Status window", "Model switch warning", "Effort switch warning"})


def test_dockerfile_pins_the_same_claude_version_as_the_dialog_registry() -> None:
    """The drift guards below find their binary by ``CLAUDE_CODE_VERSION``, so it must name the build the Dockerfile installs."""
    dockerfile = importlib.resources.files(mngr_resources).joinpath("Dockerfile").read_text()
    pinned = re.search(r'^ARG\s+CLAUDE_CODE_VERSION="([^"]+)"', dockerfile, re.MULTILINE)
    assert pinned is not None, 'the Dockerfile no longer pins claude with `ARG CLAUDE_CODE_VERSION="..."`'
    assert pinned.group(1) == CLAUDE_CODE_VERSION, (
        f"the Dockerfile installs claude {pinned.group(1)} but this file was read off {CLAUDE_CODE_VERSION}; "
        "bump both together"
    )


@pytest.mark.skipif(_CLAUDE_BINARY is None, reason=_SKIP_REASON)
def test_patterns_match_installed_binary() -> None:
    """Every pattern must still find its text in the shipped claude.

    This is the drift guard the module docstring promises. It exists because
    ``EffortCalloutIndicator`` matched a string absent from every version this repo has ever
    shipped and nothing noticed across two pins.
    """
    assert _CLAUDE_BINARY is not None
    blob = _CLAUDE_BINARY.read_bytes()
    for dialog in DIALOGS:
        if not isinstance(dialog, MatchesPattern) or dialog.get_nickname() in _ASSEMBLED_AT_RUNTIME:
            continue
        # The runtime patterns are whitespace-tolerant for wrapped panes; the binary holds
        # the unwrapped literal, so a plain-space form is what to look for here.
        literal = dialog.get_pattern().pattern.replace(r"\s+", " ")
        probe = literal.split("|")[0].replace(r"\?", "?").replace("(?:", "").replace(")", "")
        assert probe.encode() in blob, f"{dialog.get_nickname()}: {probe!r} not in binary"


@pytest.mark.skipif(_CLAUDE_BINARY is None, reason=_SKIP_REASON)
def test_shell_mode_footer_matches_installed_binary() -> None:
    """The footer is read off the same binary, but no dialog carries it."""
    assert _CLAUDE_BINARY is not None
    assert SHELL_MODE_FOOTER_TEXT.encode() in _CLAUDE_BINARY.read_bytes()


@pytest.mark.skipif(_CLAUDE_BINARY is None, reason=_SKIP_REASON)
def test_option_labels_match_installed_binary() -> None:
    """A stale option label refuses the send rather than answering it, so pin them too."""
    assert _CLAUDE_BINARY is not None
    blob = _CLAUDE_BINARY.read_bytes()
    for dialog in DIALOGS:
        if isinstance(dialog, Answerable):
            label = dialog.get_option_label()
            assert label.encode() in blob, f"{dialog.get_nickname()}: option {label!r} not in binary"


@pytest.mark.parametrize(
    "input_text, expected",
    [
        ("/compact", True),
        ("/compact  <optional custom summarization instructions>", True),
        ("/compact keep only the API decisions", True),
        ("/compactor foo", False),
        ("/compact-later", False),
        ("hello", False),
        ("please /compact later", False),
        ("", False),
    ],
)
def test_is_restored_compact_command_matches_only_the_compact_command(input_text: str, expected: bool) -> None:
    assert is_restored_compact_command(input_text) is expected


# A startup opt-in selector: a rule, a question, a few bullets, two numbered options, and no
# footer under them. Synthetic wording.
_OPT_IN_SELECTOR_ROWS = (
    "────────────────────────────────────────\n"
    "  Try the new widget?\n"
    "\n"
    "  · First benefit of the widget\n"
    "  · Second benefit of the widget\n"
    "\n"
    "  ❯ 1. Yes, try it\n"
    "    2. Not now\n"
)


def test_describe_unrecognized_pane_reports_a_footerless_selector() -> None:
    """A two-option selector with no Esc footer anywhere near the bottom."""
    shape = describe_unrecognized_pane(_OPT_IN_SELECTOR_ROWS)
    assert isinstance(classify(_OPT_IN_SELECTOR_ROWS), Unrecognized)
    assert shape.is_selector_present is True
    assert shape.selector_option_count == 2
    assert shape.is_esc_phrase_in_footer_region is False
    assert shape.is_esc_phrase_in_wide_footer_region is False


def test_describe_unrecognized_pane_finds_a_footer_with_a_verb_generic_benign_does_not_accept() -> None:
    """An 'esc to <verb>' footer GenericBenign leaves alone still shows up, so the log tells it from no footer."""
    pane = _OPT_IN_SELECTOR_ROWS + "\n  Enter to confirm · Esc to skip\n"
    shape = describe_unrecognized_pane(pane)
    assert isinstance(classify(pane), Unrecognized)
    assert shape.is_esc_phrase_in_footer_region is True
    assert shape.is_esc_phrase_in_wide_footer_region is True


def test_describe_unrecognized_pane_tells_a_footer_above_the_footer_region_apart() -> None:
    """A footer drawn above the bottom three lines is out of GenericBenign's reach but inside the wide region."""
    pane = "  Try the new widget?\n  Esc to cancel\n  ❯ 1. Yes, try it\n    2. Not now\n    3. Never\n"
    shape = describe_unrecognized_pane(pane)
    assert isinstance(classify(pane), Unrecognized)
    assert shape.selector_option_count == 3
    assert shape.is_esc_phrase_in_footer_region is False
    assert shape.is_esc_phrase_in_wide_footer_region is True


def test_describe_unrecognized_pane_reports_no_selector_on_a_bare_pane() -> None:
    shape = describe_unrecognized_pane("something we cannot name")
    assert shape.is_selector_present is False
    assert shape.selector_option_count == 0
