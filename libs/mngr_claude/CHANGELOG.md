# Changelog - mngr_claude

A concise, human-friendly summary of changes for the `mngr_claude` library. Entries are categorized using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) categories: Added, Changed, Deprecated, Removed, Fixed, Security.

For the full, unedited changelog entries, see [UNABRIDGED_CHANGELOG.md](UNABRIDGED_CHANGELOG.md).

## [Unreleased]

### Added

- Added: Claude agents report `session_title` (the custom session name, else Claude's generated title), read by the transcript streamer from `custom-title`/`ai-title` records; existing agents need `mngr upgrade`.
- Added: `ClaudeCoreAgent.read_settings_sources(host)`, the settings the host's `claude` resolves, source by source, and `is_managed_settings_file_loaded()`, whether the launch passes mngr's own `--settings` file.

### Changed

- Changed: A claude agent's turn ends about 3.5 seconds sooner: the Stop hook no longer sleeps 3 seconds but waits for the final reply and sibling Stop hooks, and the turn-end transcript flush no longer re-reads the whole transcript. `HOOK_GRACE_PERIOD` and `HOOK_POLL_INTERVAL` are replaced by `HOOK_FINAL_MESSAGE_MAX_WAIT`, `HOOK_SIBLING_START_WINDOW` and `HOOK_POLL_SCHEDULE`.
- Changed: The dialog registry targets Claude Code 2.1.355.
- Changed: mngr passes Claude its own `--settings` file in isolated mode too, for plugins to add to, unless you pass a `--settings` of your own; hooks and `settings_overrides` stay in the per-agent `settings.json`. Existing agents pick this up on `mngr create <name> --reuse --update`.
- Changed: Shared mode also rejects a `--settings` of your own inside the agent type's `command` or a single `cli_args` entry.

### Fixed

- Fixed: The Stop hook actually waits (up to 120 s) for the turn end's other Stop hooks; its sibling check matched none on current Claude Code, so a slow blocking hook left the agent reading WAITING while it worked.
- Fixed: An agent no longer reads WAITING through a continuation when a Stop hook blocks the turn end after mngr's hook marked it idle; `stream_transcript.sh` marks it active again (`stop_hook_block_heal`).
- Fixed: After code-guardian passes, the hook uploads the autofix issue file of the commit the success marker names, not whatever is checked out.
- Fixed: A send to a claude agent whose terminal shows a subagent's conversation is refused as `input_blocked`, with a reason saying how to switch back, instead of being delivered to the subagent.
- Fixed: A send while the cursor is on Claude Code's agent list no longer reports the selected row's text as a leftover draft.
- Fixed: With Claude Code 2.1.355, the live view of a streaming reply no longer goes blank while a message is queued under it, or takes in tool summaries such as "Ran 3 shell commands".

## [v0.4.0] - 2026-12-14

### Added

- Added: Claude agents' Stop hook records each in-flight background task from the Stop payload's `background_tasks` under `background_tasks/`, with its `kind` and claude's own `native_type`, so they report `RUNNING_BACKGROUND` until that work wakes them; records carry no deadline and a restart drops them. Agents created before this change write under `leases/`, which mngr does not read, so they never report `RUNNING_BACKGROUND`.
- Added: Claude common-transcript agent steps carry the claude session id as `extra.harness_session_id`, joinable to an LLM proxy's per-request log.
- Added: A blocking unrecognized Claude Code dialog logs a warning with the installed claude version, its pin, and the dialog's shape (never its text).
- Added: claude agents record `turn_end`: `COMPLETED` at `Stop`, `FAILED` at `StopFailure` (with its `error` as `native_type`), `INTERRUPTED` when an Esc is healed; existing agents need `mngr c <name> --reuse --update`.
- Added: `mngr upgrade` supports interactive claude agents, rewriting their `commands/` scripts and mngr's own hooks while keeping other settings; agents whose hooks predate mngr's separate hooks file are skipped until `mngr create NAME --reuse --update`.
- Added: `mngr upgrade` supports claude agents on remote hosts, using each host's own Claude config dir and keeping the credential-sync and auto-allow hooks as the agent was created.

### Changed

- Changed: `is_shell_command_message` moved from `imbue.mngr_claude.dialogs` to `imbue.mngr.agents.tui_utils`.
- Changed: The TUI dialog registry is verified against Claude Code 2.1.331, recognizing its reworded LSP plugin offer; a Monitor-tool watch is recorded as kind `MONITOR`.
- Changed: The Claude common transcript files the progress updates Claude 5 models write between tool calls as the step's `message` instead of `reasoning_content` ("(thinking)").
- Changed: `mngr create` refuses a `settings_overrides` hook value not shaped as Claude reads it (non-map `hooks`, or an event that is not a list of hook groups), naming the key.
- Changed: An idle claude agent's transcript streamer and converter skip cycles whose inputs are unchanged (about 6.5% to 0.3% of a core under gVisor); existing agents pick this up via `mngr upgrade`.
- Changed: `stream_snapshot.extract_message_region` returns a reply only while Claude is still writing it; the new `extract_running_turn_message_region` also returns a finished one above the turn's tool calls, and `StreamBufferState.ingest_block` returns False for rows that continue nothing read before.
- Changed: The claude common transcript (`mngr transcript`) records a pasted user message as entered, removing the `<pasted_content>` wrapper Claude Code 2.1.331+ adds to large pastes (how mngr delivers messages of 1024+ characters).

### Fixed

- Fixed: A message sent to a claude agent still running its SessionStart hooks now confirms within seconds instead of being reported unconfirmed after the 90s window.
- Fixed: Messaging a Claude agent stuck on the Bypass Permissions mode warning now fails with instructions to answer it in the agent's terminal instead of pressing Escape (which exited Claude); a start blocked by the warning explains how to accept it once.
- Fixed: The streaming snapshot no longer streams Claude's gray status lines (e.g. "Ran 3 shell commands") or the background-agents "● main" row as reply text.
- Fixed: The Stop hook finds code-guardian's `.reviewer/outputs/orchestrator_success` at the project root, so a turn ending in a subfolder still uploads autofix issues.
- Fixed: Sending a lone `?` no longer opens Claude Code's shortcuts panel and times out after 90s; it is pasted.
- Fixed: Messages with no letters or digits (e.g. `?`, an emoji) are confirmed once Claude records them.
- Fixed: A `settings_overrides` that assigns over a hook event or all of `hooks` no longer drops mngr's own hooks there (such as the Stop hook that marks the agent idle); mngr's groups follow the user's.
- Fixed: A message sent while Claude's SessionStart hooks run leaves the agent RUNNING from the moment `mngr message` returns, so a restart of an apparently idle agent (e.g. `mngr upgrade`) no longer loses the message.
- Fixed: A claude agent with `auto_allow_permissions` reads RUNNING while a hook-approved tool call runs, instead of WAITING with `waiting_reason` `PERMISSIONS` (which made `mngr message` refuse it); prompts still on screen (`AskUserQuestion`, `ExitPlanMode`, MCP input) still read `PERMISSIONS`. Existing agents need `mngr upgrade`.
- Fixed: Hooks recognize the main Claude Code process when `ps` lists it by path (macOS), so a second claude started in the work dir can no longer overwrite the agent's session and activity markers; existing agents need `mngr upgrade`.
- Fixed: The response stream (`streaming_snapshot_interval_seconds`) no longer re-sends the previous turn's reply at the start of a new turn.
- Fixed: Streamed reply text is closer to what Claude wrote: bare URLs are not turned into `[url](url)`, wrapped table cells stay whole, and leading `●` lines, the spinner and queued tool calls such as `Skill(name)` are no longer misread.
- Fixed: Pressing Esc during a turn the agent started itself (e.g. a background task's completion notice), before its first reply, no longer leaves the agent `RUNNING` until its next message; existing agents pick up the fix with `mngr upgrade`.
- Fixed: An agent whose session file does not exist (never-messaged chat, deleted session) no longer burns CPU searching all of `projects/` every second; the wider search now backs off from 5 s to a minute. Existing agents pick this up via `mngr upgrade`.

## [v0.3.1] - 2026-10-28

### Added

- Added: `version_mismatch` setting on the claude agent type: `ERROR` (default) fails `mngr create` when the installed claude does not report the pinned `version`; `WARN` logs a warning and creates on the installed binary.

### Changed

- Changed: The pinned-version check now runs whenever `version` is set, even with `check_installation = false` (which now only skips install-if-missing), and uses the shared verifier (token match of the `claude --version` banner; an empty probe is skipped).

### Fixed

- Fixed: Claude agents no longer record parts of a transcript twice (duplicate `event_id`s and repeated inference text); the raw-transcript streamer reconciles its offsets under the converter's lock and the converter keeps only the first record per source uuid.
- Fixed: The claude common transcript dropped messages the user sent while a turn was running, so `mngr transcript` and the ATIF trajectory showed the agent replying to a message nobody had sent; each such message is now recorded as a user step in order.
- Fixed: Claude agents no longer report RUNNING forever after a turn is interrupted directly in the terminal (Esc); the transcript streamer now clears the stranded active marker and emits an activity event.
- Fixed: A laptop-side `mngr list` of a remote host (modal, vps, imbue_cloud) no longer misreads a live code-guardian or fixme-fairy agent as REPLACED or DONE; the claude process name (`claude`) is now declared on the agent class and inherited by those types, instead of mngr core's own claude-only table.

## [v0.3.0] - 2026-10-22

### Added

- Added: `update_policy` field on the claude agent type (`AUTO` / `ASK` / `NEVER`, default `NEVER`) governs Claude Code's background auto-updater via `DISABLE_AUTOUPDATER=1`. **Behavior change:** local claude agents now disable the auto-updater by default; previously the per-agent config inherited your `~/.claude.json` `autoUpdates` value. Set `update_policy = "AUTO"` to opt back in. Ignored in shared (`isolate_local_config_dir = false`) mode.
- Added: `version` field pins a specific Claude Code version.
- Added: When creating a local claude agent on macOS, if mngr detects you authenticate Claude Code with a claude.ai subscription (OAuth credentials) and config-dir isolation is enabled, it warns that the isolated agent's credentials will go stale and prints the exact command to disable isolation.
- Added: `auto_disable_questions` field on `ClaudeAgentConfig` — when true, appends `--disallowed-tools AskUserQuestion` so unattended agents can't block on questions (recent Claude Code releases no longer treat AskUserQuestion as a permission prompt, so `auto_allow_permissions` alone no longer covers it). Preserves any existing `--disallowed-tools` in `cli_args`.
- Added: Send-time dialog handling (`mngr_claude.dialogs`): before a send, mngr dismisses dialogs that Escape closes harmlessly, clears a shell-mode strand, and answers dialogs opted into via the new `sensibly_deal_with_dialogs` setting (nicknames from `SELECTABLE_NICKNAMES`, or `ALL_KNOWN_DIALOGS`) by selecting the option named for each; `ALL_KNOWN_AND_UNKNOWN_DIALOGS` also presses `1` on an unrecognised numbered selector. Anything else refuses the send with an error naming what is in the way. `post_submit_dialog_observe_seconds` (default 2.0) sets how long mngr waits for the pane to change after each key it presses at a dialog.
- Added: Context compaction support for `mngr autocompact`: idle time and context-token count read from the transcript tail (`ClaudeCompactionTranscriptScanner`), `/compact <instructions>`, and `ClaudeAgent.request_compaction` (bounded message-lock wait, idle re-check).
- Added: `PreCompact` / `PostCompact` hooks record compaction state in the agent state dir (a `compacting` marker while one runs, `last_compaction.json` after) and emit activity events. New agents only.
- Added: `output_style` (written as `outputStyle` in the managed settings, validated against `.claude/output-styles/` at provisioning) and `append_system_prompt` (a list joined into one `--append-system-prompt` flag, so `__extend` stacks roles) claude agent settings.
- Added: Provisioning installs a Chat-context `meta+q` -> `chat:cancel` keybinding in the user-scope `keybindings.json`, never overriding an existing `meta+q` (`ensure_chat_cancel_tap_keybinding`, `is_tap_binding_active`).
- Added: `mark_claude_agent_idle` clears an agent's `active` / `permissions_waiting` markers and emits an activity event, for clients that interrupt a turn out-of-band.
- Added: Provisioning seeds `model_state.json` in the agent state dir from the model, effort level and fast mode set in `settings_overrides` (skipped when no model is set).
- Added: The interactive claude agent's stderr is also copied (via `tee`) to `stderr.log` in the agent state dir, truncated per launch. The pane's shell must now support process substitution (bash/zsh/ksh).

### Changed

- Changed: Renamed the claude agent type's `use_env_config_dir` option to `isolate_local_config_dir` and **flipped its meaning** — it now defaults to `true` (each local agent gets its own per-agent Claude config dir, so mngr never touches your default config). Set `isolate_local_config_dir = false` to share the user's `$CLAUDE_CONFIG_DIR`. The old key is still accepted as deprecated (emits a deprecation warning); setting both to contradictory values is an error. Only affects local agents; remote agents always use an isolated config dir.
- Changed: mngr's hooks now bake into the per-agent config-dir `settings.json` (`$MNGR_AGENT_STATE_DIR/plugin/claude/anthropic/settings.json`, the "user" settings layer Claude reads from `$CLAUDE_CONFIG_DIR`) instead of the project's `.claude/settings.local.json`. This keeps mngr-injected hooks out of the "normal" Claude config that plain (non-mngr) `claude` reads, fixing `mkdir: cannot create directory '/events': Permission denied`-style errors from hooks firing outside mngr. Note: existing leaked hooks in `settings.local.json` must be cleaned up manually.
- Changed: `settings_overrides` is now applied as a **config-consistent patch** folded onto the home `settings.json` (replacing the previous deep-merge-by-default). A bare key assigns with a recursive narrowing guard; merge intent (extend vs replace-without-guard) is declared in a Claude-compatible top-level `__mngr_merge` map (e.g. `{"permissions.allow" = "extend"}` / `"assign"`) that vanilla Claude ignores. Raw `__extend` / `__assign` leaf suffixes are rejected (they would have leaked into `settings.json` as junk keys); the narrowing error prints the exact `__mngr_merge` patch to add (the full nested patch: `extend` for a dict that would drop a sibling key, `assign` for a replaced list/value). A `__mngr_merge` key in the synced home settings base is stripped.
- Changed: `settings_overrides` accumulates across config scopes (user < project < local) and `parent_type` inheritance per-key, instead of a higher/child scope replacing the entire lower/parent value. Cross-scope narrowing surfaces through the standard flag-gated error.
- Changed: Shared Claude config mode (`isolate_local_config_dir = false`) now dismisses the cosmetic startup dialogs (trust, onboarding, effort callout, cost threshold) directly in your default Claude config and honors `auto_dismiss_dialogs`, so they no longer intercept automated input. Previously shared mode left the config untouched, so a fresh `~/.claude.json` re-triggered the trust/onboarding screens on every agent. mngr never accepts bypass-permissions mode via the global config.
- Changed: `mngr create` no longer requires `.claude/settings.local.json` to be gitignored across the board (now enforced only by the `claude_subagent_proxy` plugin when it actually rewrites the file).
- Changed: A user-supplied `--settings` in `cli_args` / `agent_args` now passes through to `claude` verbatim. In `use_env_config_dir` mode (which uses a private managed `--settings` file) a user-supplied `--settings` is now rejected at provision with a `UserInputError`.
- Changed: `mngr message` to a claude agent now confirms submission by finding the message's own content in claude's durable transcripts (both the native session JSONL and mngr's raw `logs/claude_transcript/events.jsonl` copy), instead of the tmux `wait-for` signal — whose latch-on-unconsumed-signal semantics could cause a send to report success for a message that was never submitted. Emoji-only / punctuation messages fall back to observing any new enqueue/user record; slash commands (`/clear`, `/compact`, …) use a relaxed policy that never hard-fails. Existing agents are fully supported without reprovisioning.
- Changed: The claude common transcript now emits ATIF-shaped `header` / `step` / `observation` records, replacing `user_message` / `assistant_message` / `tool_result`: full-fidelity tool arguments and outputs, thinking as `reasoning_content`, one step per LLM inference (lines grouped by `message.id`), native Task subagents marked `is_sidechain`, compactions as `context_management` system steps, and a per-agent-unique header `event_id`. The newest in-flight inference is held back until complete, so a live reader of the common transcript lags by up to one inference.
- Changed: Renamed the `auto_dismiss_dialogs` setting to `auto_dismiss_dialogs_at_startup`; the old name is rejected as an unknown field.
- Changed: `imbue.mngr_claude.stream_json` is now an `anthropic`-free facade over the new `stream_json_impl`, so the SDK loads only when a Claude stream is produced or consumed (cutting `mngr` startup imports). `validate_stream_event`, `classify_stream_event`, `parse_stream_event` and `parse_assistant_message` are typed `Any` on the facade; import them from `stream_json_impl` for precise types.
- Changed: mngr's seeded Claude config turns off the LSP-plugin install offer (all config modes) and the diff sidebar (`diffSidebarOpen`, isolated config dirs); unattended agents also get `feedbackDrafts` set to `"off"` and `feedbackSurveyRate` to `0`.
- Changed: `mngr message` with an unrecognized slash command (e.g. `/zzz`) returns in about 2 seconds with a warning that Claude rejected it, instead of waiting out the relaxed window and reporting success.
- Changed: Message sends spawn far fewer processes (16 to 6, together with the mngr changes).
- Changed: Lower idle CPU cost of the transcript watchers: `common_transcript.sh` skips conversion when the raw transcript is unchanged, and `stream_transcript.sh` counts all session files in one `wc` per poll and finds a not-yet-written session file with a shell glob instead of running `find` every second.
- Changed: `imbue-mngr-claude` depends on `imbue-overlay` for config merging (the PyPI name `overlay` is an unrelated project).

### Removed

- Removed: The `DialogIndicator` family, superseded by `mngr_claude.dialogs`.

### Fixed

- Fixed: In shared mode (`isolate_local_config_dir = false`), `CLAUDE_CONFIG_DIR` is now propagated only when your shell already exported it; left unset otherwise so claude resolves its real `~/.claude.json` (onboarding state, theme, trust, history). A prior fix had forced it to `~/.claude`, which pointed claude at an inner stub file lacking the onboarding state — so every new shared-mode agent re-showed the theme/onboarding screen.
- Fixed: In shared mode, mngr's hooks are now installed when shared mode is set via the current `isolate_local_config_dir = false` flag (previously they were only installed via the deprecated `use_env_config_dir = true` alias).
- Fixed: A claude agent stays RUNNING through a turn started by a queued prompt or background-task notification, and through a continuation after another Stop hook blocks the turn end (exit 2); previously it read WAITING while working.
- Fixed: A claude agent whose turn ended on an API error (usage limit, rate limit, prompt too long) now reports WAITING instead of staying RUNNING forever (`StopFailure` hook); picked up on next provisioning.
- Fixed: `mngr list` reports a claude agent blocked on a permission dialog or `AskUserQuestion` as WAITING rather than RUNNING, and no longer shows a `plugin.claude.waiting_reason` field on non-claude agents.
- Fixed: Restart deadlocks from a stale `claude_session_id` ("No conversation found" then "Session ID ... is already in use"): the resume gate checks the exact session file claude resumes, and the launch chain falls back to `--resume <agent-uuid>`. Applies after re-provisioning.
- Fixed: A `claude` run from inside the agent (e.g. a Bash tool call) no longer fires mngr's hooks against the agent's state, which overwrote `claude_session_id` and cleared the `active` marker mid-turn.
- Fixed: In conversations with prior turns, whose echoed messages carry the same `❯` glyph as the input box, sends are no longer typed into an open dialog (e.g. `/config`, `/model`, `/theme`) or appended to a past turn; the input box is located by its position at the bottom of the pane.
- Fixed: `!`-prefixed messages no longer strand the agent in shell mode: `!<command>` runs the command, a bare `!` is inert, the input box's dim hint text is no longer mistaken for typed text, and a human's unsubmitted `!<command>` refuses the send with an actionable error.
- Fixed: A message sent after a cancelled `/compact` no longer becomes compaction instructions; the leftover `/compact` is cleared from the input box first.
- Fixed: Background tasks (activity tracking, transcript streaming and conversion, response streaming) keep running after the agent is renamed; older agents pick this up after their next `mngr start`.
- Fixed: Claude's streaming output reaches the stream buffer in terminals (e.g. on macOS) where Claude draws the content-block marker as U+23FA instead of U+25CF; streaming was silently off there.
- Fixed: The common transcript no longer contains empty "(no content)" turns from thinking-only messages or fake user turns from slash-command plumbing, and tool results converted in a later pass carry the real tool name instead of "unknown".
- Fixed: Threads the plugin starts (now via `start_mngr_thread`) no longer leak their gevent Hub and its pipe pair for the life of the process.

## [v0.2.17] - 2026-06-18

### Added

- Added: `ClaudeAgent` declares the new capability mixins (`HasStreamingSnapshotMixin` → `SupportsLiveOutputMixin`, `HasUnattendedModeMixin`, `HasVersionManagementMixin`, `CliBackedAgentMixin`, `HasSessionAdoptionMixin`), so these capabilities are code-detectable in the agent capability matrix. Session-adoption logic moved from `on_after_provisioning` into an `adopt_session` method.
- Added: `mngr create --yes` now dismisses claude's first-run dialogs (onboarding, effort callout, work-dir trust) in the per-agent config. Previously these were only auto-dismissed for remote/unattended agents or explicit `auto_dismiss_dialogs`. `--yes` deliberately does not accept bypass-permissions mode; tool auto-allow stays governed by `auto_allow_permissions`/unattended.

### Changed

- Changed: Split `ClaudeAgent` into a shared `ClaudeCoreAgent` base and an interactive `ClaudeAgent(ClaudeCoreAgent, InteractiveTuiAgent, ...)` subclass. `HeadlessClaude` now extends `ClaudeCoreAgent` directly, so the headless variant no longer structurally inherits interactive-only capabilities. User-visible: `--adopt-session` is now rejected for `headless_claude` with a clear error, instead of being silently accepted and never resumed (headless runs `claude --print`, not `--resume`).
- Changed: The session-adoption CLI option moved out of the claude plugin into core. The option is now `--adopt` (with `--adopt-session` kept as an accepted alias) and is shared by every interactive agent. Claude reads the adopted session ids from the first-class `CreateAgentOptions.adopt_session` field.
- Changed: `ClaudeCoreAgent` now installs claude through the shared `ensure_cli_installed` helper (consent-gated locally, config-gated remotely; pinned to the configured version), then calls `reconcile_installed_version` to verify the present binary matches any pinned `version`. Install / version-mismatch failures now raise `AgentInstallationError` rather than `PluginMngrError`.
- Changed: Adapted to the unified live-output contract. `ClaudeAgent` inherits `SupportsLiveOutputMixin` directly, exposes its streaming snapshot via `get_live_output_path()`, and supplies a `SnapshotDeltaReader` from `make_live_output_reader()`. The snapshot parsing/diffing (`compute_stream_delta` and friends, previously in `mngr_robinhood`) moves into the new `imbue.mngr_claude.stream_buffer` module. `HeadlessClaude` keeps streaming `claude --print` stream-json via the shared tail loop in mngr; the agent supplies a `StreamJsonReader`. No user-visible behavior change.
- Changed: The claude common-transcript converter now emits `finish_reason` instead of `stop_reason` (aligning with the OpenTelemetry GenAI vocabulary) and an ordered `parts[]` array on assistant records preserving the source interleaving of text and tool-use blocks.

### Fixed

- Fixed: Resuming a Claude agent and immediately sending a message no longer drops keystrokes into a still-replaying transcript. The TUI-ready indicator is now the input-prompt glyph (`❯`) instead of the "Claude Code" welcome banner (which only renders on a fresh start, not on resume).
- Fixed: `--adopt A --from X` (combined explicit-adopt plus clone) no longer refuses on a whole-directory clobber. The explicit session is copied into the destination's encoded project dir first, and the clone's rekey merges the source-encoded subdir's files into it non-destructively; a genuine per-file collision still raises `AgentStartError`.
- Fixed: A `--from` clone whose source has no resumable session now warns and adopts nothing (rather than raising) — `--from` is a workspace clone, so carrying the source's conversation forward is a bonus. Explicit `--adopt` failures and the per-file merge collision remain hard errors.

## [v0.2.16] - 2026-06-16

### Changed

- Changed: Common-transcript converter's event-conversion logic moved out of the inline `python3` heredoc in `common_transcript.sh` into a standalone `common_transcript_convert.py` (provisioned alongside the shell script), so it is type-checked, linted, and unit-tested directly. Malformed raw-transcript lines, unreadable existing-output lines, and transcript lines whose `message` is `null` are dropped silently rather than aborting the conversion run.
- Changed: Common-transcript watcher no longer echoes converter errors to the agent's pane — a genuine conversion error is recorded in the structured log only.
- Changed: Session-preservation-on-destroy now uses the shared `preserve_agent_state` / `preserve_host_agents_on_destroy` helpers in mngr core instead of an inline copy. The preserved file set, the `preserve_sessions_on_destroy` config option, and the online/offline behavior are unchanged. The offline host-destroy path now also filters discovered agents by agent type.

### Fixed

- Fixed: Synchronous transcript flush at turn end now runs on every turn-end path — not just `wait_for_stop_hook.sh`'s `run_post_completion`, which is skipped on the no-`/proc` fast path (macOS / local agents) and on the SIGTERM/SIGINT handler. The flush moved into `mark_inactive`, which every path calls before clearing the `active` marker, so a WAITING-signal consumer can no longer outrun the converter on those paths. The flush's lock-acquire wait is bounded per call (2s for SIGTERM/SIGINT, 30s for normal turn-end) via the portable `MNGR_CONVERT_LOCK_TIMEOUT` rather than `timeout(1)` (macOS lacks it).

## [v0.2.15] - 2026-06-16

### Changed

- Changed: `wait_for_stop_hook.sh` now flushes the transcript pipeline (synchronous `--single-pass` of the raw streamer and common-transcript converter) before clearing the `active` marker, so consumers reading the common transcript on a WAITING transition cannot outrun the converter. The flush and the convert lock come from the shared `mngr_common_transcript_lib.sh` rather than being duplicated per agent.
- Changed: `waiting_reason` field in `mngr list` is now gated on the agent's `active` (in-turn) marker — a stranded `permissions_waiting` file that outlived its turn reports `END_OF_TURN` instead of wrongly showing `PERMISSIONS`.

## [v0.2.14] - 2026-06-15

### Added

- Added: `imbue.mngr_claude.stream_json`, a shared typed boundary for the Claude partial-message stream-json envelope (defined against the `anthropic` SDK's `RawMessageStreamEvent` union and `anthropic.types.Message`). `mngr ask`'s headless reader now parses partial-message events through it; an event variant newer than the installed `anthropic` package degrades gracefully (skipped, or falls back to a lenient text scan) rather than dropping the response. Adds `anthropic` as a new dependency (unpinned; imported for its typed models only -- mngr still drives the `claude` CLI and makes no API calls).

### Changed

- Changed: `mngr create --adopt-session` now validates the session ID up front (before any host or worktree is created), so an unknown or ambiguous ID fails fast with a clean `Error:` message instead of crashing mid-provisioning with an "Unexpected error" traceback. The "session not found" message no longer enumerates every searched directory.

## [v0.2.13] - 2026-06-13

### Added

- Added: `claude_process_started` marker file (touched by the `SessionStart` hook) whose mtime gives consumers a restart boundary — any transcript event older than it belongs to a turn the current process did not run.
- Added: `mngr create --adopt-session <session-id>` now also resolves a bare session ID against every live local mngr agent's per-agent config dir and against preserved-session files of destroyed agents (previously only the current / user-scope Claude config dirs). `--adopt-session` is repeatable; every named session is made available, while only the last is resumed on startup. Only the local host dir is scanned.
- Added: Conformance test asserting claude's emitted common-transcript records validate against the canonical envelope schema (`imbue.mngr.agents.common_transcript_records`).

### Changed

- Changed: Claude session preservation rewritten onto core mngr's shared `preserve_agent_data` machinery, working against either an online host or a volume-backed offline host. Sessions, the raw and common transcripts, and the session-id history are still preserved before the agent state directory is deleted, but preserved files now mirror the agent state directory verbatim under `<local_host_dir>/preserved/<agent-name>--<agent-id>/` instead of the old `preserved_sessions` location — a switch-forward change (previously preserved sessions are left in place).
- Changed: `ClaudeAgent` now supplies its own "message accepted" probe (a shell command that reads the latest `enqueue` event from the Claude transcript event log and prints its ISO-8601 timestamp) to mngr's shared submission-confirm path. This is the Claude-specific knowledge that previously lived hardcoded in the shared `tui_utils` module; moving it into the plugin keeps `tui_utils` agent-neutral while preserving the fast-confirm-on-enqueue behavior for Claude agents.
- Changed: A skill-provisioned agent's primary skill (e.g. `code-guardian`, `fixme-fairy`) is now installed into the agent's per-agent config dir (`$CLAUDE_CONFIG_DIR/skills/<name>/SKILL.md`) instead of leaking through global `~/.claude/skills/` into every local agent. `skills/` is now synced via child-level symlinks (mirroring `plugins/`) so the per-agent skill can live as a real file alongside symlinked user skills. The local install is now silent (matching the always-silent remote install).
- Changed: `.claude/settings.local.json` gitignore preflight/provisioning check delegates to the shared `check_path_gitignore_status` helper in `mngr.api.git`. No user-visible behavior change.

### Fixed

- Fixed: A Claude agent restarted or resumed mid-turn no longer stays stuck at the `RUNNING` lifecycle state. The `active` marker (set on `UserPromptSubmit`, cleared by `Stop` / idle `Notification`) used to outlive a turn abandoned by an abnormal exit (container restart, OOM, crash); the `SessionStart` hook now clears the `active` / `permissions_waiting` markers on `startup`/`resume` (a fresh, not-mid-turn process), so the lifecycle state self-heals on the next (re)start. `compact` is excluded because auto-compaction fires mid-turn while Claude is genuinely active.
- Fixed: Provisioning a local Claude agent no longer creates self-referential symlink loops inside the user's shared `~/.claude/` (e.g. `~/.claude/skills/skills -> ~/.claude/skills`). `_sync_user_resources` used plain `ln -sf` as idempotent, but the second-and-later provision dereferenced the existing destination symlink and nested a new link inside the shared source; all sync symlinks now use `ln -sfn` (`--no-dereference`), which replaces the destination symlink instead of following it.

## [v0.2.12] - 2026-06-08

### Added

- Added: Approximate response streaming for Claude agents, driven by watching the agent's tmux pane. A new `streaming_snapshot_interval_seconds` (float, default `0.0`) on the `claude` agent type config enables a background watcher that writes the in-progress assistant text to `$MNGR_AGENT_STATE_DIR/plugin/claude/stream_buffer` every N seconds; `<= 0` (the default) leaves existing behavior unchanged. The buffer carries the id of the last complete assistant message plus the in-progress text reverse-mapped from the terminal rendering back into markdown, and is emptied when the agent goes idle.
- Added: `resources/stream_snapshot.py` watcher script (stdlib-only) that captures the tmux pane, identifies the latest assistant-text block, and reverse-maps markdown formatting (bold/italic, inline code, links, blockquotes, lists, code blocks, tables) from the rendered pane. Provisioning fails fast if streaming is enabled but the host lacks `python3`.
- Added: `ClaudeAgent.get_stream_buffer_path()` so other code (e.g. `mngr robinhood`) can locate and read the buffer.

## [v0.2.11] - 2026-06-05

### Fixed

- Fixed: Aligned the workspace's `imbue-mngr*==` pin stragglers in `pyproject.toml` with the satellites bumped in main's release commit. Previously the workspace constraint graph was unsatisfiable, which would have broken the `apps/minds` ToDesktop bundle build at `uv lock` time (day-to-day dev hides this because `[tool.uv.sources]` redirects every `imbue-mngr-*` to its workspace path, bypassing the `==` pin).

## [v0.2.10] - 2026-06-01

### Changed

- Changed: `on_before_create` hook implementation (used for `--adopt-session` validation) updated to accept the new `mngr_ctx` parameter now passed by mngr; simplified to require the agent type to be `claude` (no longer special-cases an unset type, since `CreateAgentOptions.agent_type` is now always set).

### Fixed

- Fixed: `--adopt-session` no longer rejects valid Claude agent subtypes. It now accepts any agent type that resolves to a Claude agent (including config-defined templates like `write-plus` whose `parent_type` chain reaches `claude`), instead of only the literal `claude` type name. The check routes through the centralized `resolve_agent_type` registry rather than a string comparison.

## [v0.2.9] - 2026-05-28

### Added

- Added: `use_env_config_dir` option on the `claude` agent type config so local Claude agents share `$CLAUDE_CONFIG_DIR` instead of provisioning a per-agent dir.

### Changed

- Changed: `ClaudeAgent` now implements the new `HasTranscriptMixin` / `HasCommonTranscriptMixin` mixins; user-visible behavior of `mngr transcript <claude-agent>` is unchanged.
- Changed: `resolve_shared_claude_config_dir()` falls back to `~/.claude/` when `$CLAUDE_CONFIG_DIR` is unset (matches Claude's own default) instead of raising; `mngr robinhood` no longer keeps `ORIGINAL_CLAUDE_CONFIG_DIR` in the agent env so credential sync reads from the live `$CLAUDE_CONFIG_DIR`.
- Changed: `ClaudeAgentConfig.merge_with` follows mngr's new assign-by-default semantics — an override's `cli_args` replaces (rather than concatenates) the base's. Use `cli_args__extend = [...]` for additive layering.
- Changed: Plugin uses the structured `TmuxWindowTarget` type for tmux pane targeting; `_send_enter_and_validate` and `_preflight_send_message` now take `tmux_target: TmuxWindowTarget` instead of a bare string.

### Fixed

- Fixed: Cloned claude agent now actually resumes the source agent's conversation — `_adopt_cloned_session` renames the project subdir to the destination's realpath-resolved encoding, drops the stale `sessions-index.json`, writes the real `claude_session_id`, and carries forward `claude_session_id_history`.
- Fixed: `claude_background_tasks.sh` now uses the `=` exact-match prefix in its `tmux has-session` polling loop so it no longer leaks the transcript streamer and common-transcript converter for stopped agents when a sibling-prefix session is still alive.

## [v0.2.7] - 2026-05-11

### Fixed

- Fixed: `claude plugin update` SessionStart hook no longer hangs Modal-launched agents at the `ssh` TOFU prompt — `scripts/claude_update_plugin.sh` now uses `GIT_SSH_COMMAND='ssh -o StrictHostKeyChecking=accept-new -o BatchMode=yes'`.
