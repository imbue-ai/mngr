# Changelog - mngr_grok

A concise, human-friendly summary of changes for the `mngr_grok` library. Entries are categorized using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) categories: Added, Changed, Deprecated, Removed, Fixed, Security.

For the full, unedited changelog entries, see [UNABRIDGED_CHANGELOG.md](UNABRIDGED_CHANGELOG.md).

## [Unreleased]

### Added

- Added: The launch script records grok's credential (`login` or `api_key`) in `plugin/grok/credential`, for usage pricing.
- Added: Grok agents report `session_title` (the status line's `session_name`: first-prompt text, then grok's generated title or `/rename` name); existing agents need `mngr upgrade`.

### Changed

- Changed: The grok release-test profile and stub-model fixtures (`GrokReleaseProfile`, `running_grok_profile`, `register_grok_agent_environment_fixtures`) moved into `imbue.mngr_grok.testing` for other packages' release tests.
- Changed: A grok agent's terminal title no longer includes a spinner, which made tmux's status line and the terminal tab redraw constantly, unless `settings_overrides` sets `[ui.notifications.title] items`. Existing agents pick it up on `mngr create <name> --reuse --update`.

## [v0.1.0] - 2026-12-14

### Added

- Added: New package `imbue-mngr-grok` providing the `grok` agent type, which runs xAI's Grok Build CLI 2.x (tested with 2.0.13) under `[agent_types.grok]`: hook-driven RUNNING/WAITING lifecycle (background shells and subagents a turn leaves running are recorded under `background_tasks/` with their `kind` and grok's own `native_type`, reporting `RUNNING_BACKGROUND`; a record has no deadline and stays until grok no longer lists the task), confirmed `mngr message` delivery, shared sign-in (`share_auth`), a per-agent `GROK_HOME` isolated from Claude/Cursor config, consented folder trust, session resume/fork/preservation, install via xAI's unified installer with optional `version` pinning, and grok's codebase upload and workspace teleport turned off (telemetry follows grok's defaults).
- Added: grok agents record `turn_end` for the latest root prompt: `COMPLETED` at a root `Stop{end_turn}`, `FAILED` at `StopFailure`, `INTERRUPTED` at `StopCancelled`.
- Added: `mngr upgrade` support: rewrites mngr's `commands/` scripts, shell libraries, `hooks/mngr.json` and hook handler, then restarts an idle agent and resumes its session; agents not launched via `commands/grok_launch.sh` are skipped until `mngr create NAME --reuse --update`.
- Added: Helpers for programs on a grok agent's host: `grok_sessions.list_local_root_session_dirs`, `find_local_session_dir`, `grok_config.PROCESS_STARTED_MARKER_FILENAME` and `grok_config.write_pinned_grok_home_config`.
- Added: grok agents record model and effort in `$MNGR_AGENT_STATE_DIR/model_state.json` via an mngr-installed status-line command, so `mngr message` confirms `/model` and `/effort` switches; older agents need `mngr create <name> --reuse --update`.
- Added: grok transcripts record each top-level tool call's result as an observation (from `PostToolUse`/`PostToolUseFailure`) with `is_error`, `is_truncated`, `duration_ms` and `exit_code`; `Task` calls link to subagents by session id, and `CallDynamicTool` calls appear as the tool they name.
- Added: A command a top-level call starts in the background is recorded in `background_tasks` (`SHELL`), so the agent reads `RUNNING_BACKGROUND` after a Ctrl+C-cancelled turn until it ends; existing agents need `mngr upgrade`.

### Changed

- Changed: The grok agent runs Grok Build 2.x (xAI's `unified` channel, tested with 2.0.13) in place of 1.x: installed with xAI's unified installer, with `mngr create` refusing a 1.x `grok`; sessions read from `agent-host/sessions` (kept with `agent-host/projects` by `mngr destroy`); a turn lasts while grok keeps its run marker, with `turn_end` from `Stop`/`StopFailure`/`StopCancelled`; transcript steps other than user steps are timed when mngr reads them. Ctrl+O and `1` on a permission card are no longer refused. An agent created on 1.x resumes its session after `mngr upgrade <name>` once grok is 2.x.
- Changed: Ctrl+C sent through mngr stops the agent's running subagents with the turn (`[ui] cancel_subagents_on_turn_cancel = "always_stop"`), so the agent reads `WAITING` once the turn ends; existing agents need `mngr create <name> --reuse --update`.
- Changed: mngr can press Ctrl+C into a turn waiting on a background task's output (Studio's stop button, `send_key_chord_to_agents`); the turn ends as cancelled and the task keeps running.
- Changed: `mngr message` fails immediately with an explanation when grok's last turn hit a rate limit and grok shows no composer (e.g. the usage-limit card), instead of timing out after 30 seconds.
- Changed: The prompt grok rewrites into its transcript after `/compact` shows as a system step in `mngr transcript`.
- Changed: `mngr start` waits for grok's SessionStart hook, so a grok that exits at launch makes `mngr start` exit 1 and list the agent under `failed_agents`.
- Changed: `config.toml` pins the grok settings mngr needs to drive the agent (e.g. `[ui] screen_mode`, `follow_up_behavior`, `single_ctrl_c_quit = false`, `[keys] vim`, `[sandbox] profile`), overridable only via `settings_overrides`, and the launch unsets `AGENT_CLI_EXIT_ON_COMPLETION` and the `GROK_*` variables that would override them; existing agents need `mngr create <name> --reuse --update`.
- Changed: The transcript shows tool calls (including `Task` subagent calls) and submitted prompts within about a second, from grok's `PreToolUse` and `UserPromptSubmit` hooks; calls grok did not run get a content-less result marked `is_permission_denied` or `is_result_missing`.
- Changed: `mngr create` fails up front when a grok agent's `settings_overrides`, `cli_args` or arguments after `--` change a setting mngr relies on (e.g. `[ui] multiline_default`, `screen_mode`, `[keys] vim`, `[sandbox] profile`, `--minimal`, a `--sandbox` other than `off`).
- Changed: `mngr message` refuses grok's mode-switching commands (`/multiline`, `/compact-mode`, `/minimal`, `/vim-mode`, `/settings`), and mngr refuses to press Ctrl+D.
- Changed: grok agents turn off grok's feedback-drafting tool (`[features] send_feedback_tool = false`, overridable via `settings_overrides`); `/feedback` still works.

### Removed

- Removed: The `events/grok/hook_failures` events, `grok_config.compute_session_bucket_name`, `SessionBucketNameError` and `parse_launch_env_work_dir`; `list_local_root_session_dirs` and `find_local_session_dir` return 2.x store directories, which hold no transcript.
