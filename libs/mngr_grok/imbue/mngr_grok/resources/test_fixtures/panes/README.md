# Grok Build pane captures

Plain `tmux capture-pane -p` text of grok's terminal UI, produced by grok **2.0.13** (xAI's `unified` channel) in a private tmux server.
`grok_screen_test.py` reads every capture through `manifest.toml`, which records what each predicate in `grok_screen.py` must return for it.

The `gates_consent_notice` and `gates_paywall` captures are the exception: they come from grok **1.0.62**.
Grok 2.0.13 showed neither on the stub model, without a credential, or with the one real account tried; no capture here comes from a real account.
Their last line is the version badge without a channel tag (`Grok Build  1.0.62`); 2.0.13's badge, `Grok Build  2.0.13 [unified]`, is in the `trust_dialog` and `gates_sign_in_failed` captures.

## How the captures were made

- Pane size: 170x48 by default; names starting `w100`, `g100` or `p100` are 100x30, names starting `w80` are 80x24, and names starting `drop_` or `wait_` are 200x50, the size of an mngr agent's pane.
- Model and login: a local stub model named `Stub` behind an API key. The two 1.0.62 captures use an auth-provider command against a local stub of xAI's endpoints with the model `grok-4.6`. The `gates_sign_in_` captures use no model and no credential, on Linux, with every proxy on a closed port, so the sign-in server is unreachable.
- Permission mode: ask, except `int_5b_tool_busy`, `bg_shell_*` and `wait_*`, which run in always-approve (`Stub · always-approve`).
- Launch: `--session-id <session id>` by default; `--resume <session id>` for `*_i_resume_*`; a bare `grok` (no session flag) for `g170_welcome_*`, `g100_welcome_*`, `*_trust_dialog_*` and `gates_*`.

## Normalisation

- The capturing scratch directory is replaced by `/tmp/scratch`.
- Clock times in the transcript read `0:00 PM`.
- The header path (`/p/t/c/-/b/s/g/p/a/w170/work`) is grok's own abbreviation of the work directory and is kept.

## What each capture shows

Width-prefixed captures (`w170_`, `w100_`, `w80_`) come from one scripted session per width:

| Suffix | Screen |
|---|---|
| `k_launch_03` | `--session-id` launch with the `Starting session…` spinner row |
| `k_launch_04` | first ready frame of that launch |
| `a_fresh_t05` | fresh session 5 s after launch, before any prompt |
| `b_fresh_typed`, `d_idle_typed` | text typed into an idle composer (`Enter:send`) |
| `c_idle_after_turn` | idle after one turn |
| `d_idle_typed_ctrlc_01`, `d_idle_after_ctrlc_t3` (170 only) | Ctrl+C cleared the typed text |
| `e_busy_empty` | a turn running, empty composer (`Ctrl+c:cancel`) |
| `f_busy_typed` | a turn running, text in the composer (`Enter:queue`); hints are cut from the right at 100 and 80 columns, where 80 columns lose `Ctrl+c:cancel` |
| `g_busy_queued1`, `g_busy_queued2` | one and two queued follow-ups (`▾ Queued N` over `#N` rows, `Enter:send now`) |
| `g_busy_queued1_typed` | one queued follow-up and a second message typed in the composer |
| `g_after_queue_drained` | idle after both queued follow-ups ran; grok opened the last one on its own page, so the pane starts at its prompt |
| `h_ctrlq_01` | one Ctrl+Q (`Ctrl+q:press again to quit`) |
| `h_ctrlq_02` (170 only) | the next frame, after the confirmation lapsed |
| `h_after_quit_shell` (170 only) | the shell after grok quit |
| `i_resume_03` | `--resume` launch with the `Resuming session…` spinner row |
| `i_resume_04` | the resumed transcript, ready |
| `i_resume_t10` (170 only) | the resumed session 10 s after launch |

Other captures (170x48 unless named otherwise):

| Capture | Screen |
|---|---|
| `g170_welcome_t05`, `g100_welcome_t05` | bare launch: the welcome screen, last line `Signed in with API key  │  [unified]` |
| `g170_welcome_typed`, `g170_welcome_after_turn` | text typed on the welcome screen; idle after that turn |
| `g170_trust_dialog_t05`, `g100_trust_dialog_t05` | the folder-trust dialog |
| `int_5a_busy_typed_before_ctrlc`, `int_5a_after_ctrlc_01`, `int_5a_turn_finished` | Ctrl+C with text in the composer during a turn: cleared, turn still running, then finished |
| `int_5b_gap0.3_after_01`, `int_5b_gap0.3_after_02` | a second Ctrl+C 0.3 s after a cancelling one: `press again to quit`, then the next frame, after the confirmation lapsed |
| `int_5b_tool_busy` | a foreground tool running (`Ctrl+b:send to bg`) |
| `int_5c_idle_ctrlc_01`, `int_5c_idle_ctrlc_02` | Ctrl+C on an idle composer, then the next frame, after the confirmation lapsed |
| `int_5c_after_fast_double_press` | the shell after two quick Ctrl+C presses quit grok |
| `int_5d_busy_queued`, `int_5d_after_ctrlc_01`, `int_5d_settled` | Ctrl+C with a follow-up queued: the queued message starts at once |
| `bg_shell_after_turn`, `bg_shell_after_wake` | idle with a background command still running (`▾ Tasks 1`); idle after grok's follow-up turn for it |
| `p170_paste_six_line_over_1024_composer`, `p100_…` | a 6-line bracketed paste as the chip `[Pasted: 6 lines]` under a preview box |
| `p170_paste_four_line_paste_composer` | a 4-line paste as `[Pasted: 4 lines]` |
| `p170_paste_three_line_paste_composer`, `p170_paste_one_line_1500_composer` | a 3-line paste and a 1507-character line, shown inline |
| `p170_keys_five_line_under_1024_composer` | five lines sent with `send-keys -l`, shown inline on five composer rows |
| `p170_busy_paste_six_chip`, `p100_…` | the 6-line chip in the composer of a busy session with two follow-ups queued |
| `p170_queued_long_single`, `p100_…` | a long single-line follow-up queued, its row cut with `…` |
| `p170_queued_multi` | a three-line follow-up queued as `MULTIQ first line (+2 lines)` |
| `p170_queued_paste_six`, `p100_…` | the 6-line paste queued as its first line plus `(+5 lines)` |
| `p170_queue_drained` | idle after the queue ran |
| `perm_card`, `perm_card_after_typing` | a permission card in place of the composer (`2/4:select`); the same card after text was typed at it |
| `perm_card_always_approve_selected` | the card after three Tab presses moved the selection to its always-approve option |
| `perm_subagent_card` | the permission card for starting a subagent (`2/3:select`) |
| `perm_after_escape` | the permission card with the scrollback focused (`Tab:permission`) |
| `perm_after_ctrlc` | after Ctrl+C on the card: scrollback focused, the composer showing the placeholder `Build anything` |
| `perm2_sb_after_paste`, `perm2_sb_after_enter` | a paste landing in the composer from scrollback focus; idle after it ran |
| `focus_after_escape`, `focus_after_typing` | Esc on an idle composer (no focus change); text typed after it |
| `sessions_q8_N1_typed_new` | `/new` typed, with the slash-command list above the composer |
| `gates_consent_notice_default_title_and_label` | grok 1.0.62's terms notice (`Got it  a`, `Quit  q`) |
| `gates_paywall_free_tier_default_cta` | grok 1.0.62's subscription paywall (`Tier: Free  [Refresh]`, `Logout  ctrl+l`) |
| `gates_sign_in_waiting_for_browser` | a grok with no credential, 2 s after launch: it waits for a sign-in in the browser (`esc  continue signed out    ctrl+q  quit`), with no version badge |
| `gates_sign_in_failed` | the same grok 12 s later, the sign-in failed: `Sign in with Cursor  l` and `Quit  q` over the placeholder composer |

Captures from the dropped-cancel check (200x50), around one Ctrl+C before the first reply of a turn, which grok drops and whose prompt it puts back in the composer:

| Capture | Screen |
|---|---|
| `drop_waiting_for_response` | the turn before its first reply (`Waiting for response…`) |
| `drop_restored_one_line`, `drop_restored_five_lines` | idle, the restored one-line and five-line prompt in the composer (`Enter:send`) |
| `drop_restored_pasted_six_lines` | idle, a restored 6-line pasted prompt as the chip `[Pasted: 6 lines]` under its preview box |
| `drop_after_clearing_ctrlc` | 1 s after a second Ctrl+C cleared the restored chip (`Input cleared` toast): idle and empty |

Captures from the mid-turn send check (200x50), while a turn waits on a background command's output (`Await`):

| Capture | Screen |
|---|---|
| `wait_task_output_empty` | the waiting turn's spinner row (`background sleep…`) over `▾ Tasks 1`, with no `Ctrl+c:cancel` |
| `wait_task_output_typed` | text typed in the composer (`Enter:send`) |
| `wait_task_output_queued` | that text queued as `#1` above an empty composer; the footer has no `Enter:send now` |

`messages/` holds the exact text of the long, multi-line and pasted messages whose queued rows the `p*` captures show.
