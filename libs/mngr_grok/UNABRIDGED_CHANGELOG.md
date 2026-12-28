# Unabridged Changelog - mngr_grok

Full, unedited changelog entries consolidated nightly from individual files in `libs/mngr_grok/changelog/`.

For a concise summary, see [CHANGELOG.md](CHANGELOG.md).

## 2026-12-27

A grok agent's terminal title no longer starts with a spinner, so tmux's status line and the terminal tab stop redrawing on every spinner frame. When `settings_overrides` leaves `[ui.notifications.title] items` unset, mngr writes grok's default items without `spinner` (`["action-required", "activity", "session-name", "grok"]`). Existing agents pick it up on `mngr create <name> --reuse --update`.

## 2026-12-20

A grok agent's status-line command writes the session's title to `status/session_title` in its state dir, which `mngr list` publishes as the agent's `session_title`: the `session_name` grok gives its status line, which is text taken from the first prompt until grok generates a title, then that title, and a `/rename` (`/title`) name from the moment it is set. The file is written only when grok sends a non-blank name that changed, and never removed. Existing agents pick this up via `mngr upgrade`.

## 2026-12-16

The grok binary contract test of a turn cancelled before its first reply is marked flaky: on 2026-12-16 grok's run marker was still empty for the held turn when the test read it, and the test passed on a re-run of the same commit.

## 2026-12-15

The grok binary contract test of a `!` shell command's run marker is marked flaky: on 2026-12-15 the message sent after the shell commands reached the transcript after the test read it, and the test passed on a re-run of the same commit.

`test_grok_agent_confirms_a_message_and_reports_its_turn` waits for the hook log line it checks rather than for the active marker to go. The hook handler removes the marker before it appends its log line, so the test could read the log in between and fail.

Each time it starts grok, the launch script records the credential grok runs on in `plugin/grok/credential`: `login` when grok's credential file holds a sign-in, which grok uses over `XAI_API_KEY`, else `api_key`. `imbue-mngr-grok-usage` reads it to tell subscription cost from API cost.

The grok release-test profile (`GrokReleaseProfile`, `running_grok_profile`) and the fixtures that keep a test's grok agents on the stub model (`register_grok_agent_environment_fixtures`) moved into `imbue.mngr_grok.testing`, so other packages' release tests can drive grok agents. The stub model can report three quarters of each prompt's tokens as cached (`GrokStubScenario.is_prompt_mostly_cached`).

## 2026-12-09

`mngr create` fails before it sets anything up, naming the key, the value mngr requires and the fix, when a grok agent's `settings_overrides` changes or drops `[ui] multiline_default`, `compact_mode`, `screen_mode` or `follow_up_behavior`, `[keys] vim`, `[hints] new_session_worktree_mode` or `[sandbox] profile`, or its `cli_args` or arguments after `--` pass `--minimal` or a `--sandbox` other than `off`.

A grok agent's `config.toml` sets `[features] send_feedback_tool = false`, so on grok's daemon route the model is not offered grok's tool for drafting feedback to xAI; `/feedback` still works, and `settings_overrides` can turn the tool back on. The launch removes `GROK_SEND_FEEDBACK_TOOL`.

- `mngr message` refuses `/multiline` (`/ml`), `/compact-mode`, `/minimal`, `/vim-mode` and `/settings` with its aliases, in any letter case: mngr cannot drive grok in the mode they switch to. Run them from `mngr connect`, and switch the mode back off before mngr sends again.

- mngr refuses to press Ctrl+D, which quits grok like Ctrl+Q.

A grok agent no longer reads `WAITING` between a background subagent's end and grok's follow-up turn. Grok 2.0.13 marks that turn's run a few milliseconds after it starts the subagent's `SessionEnd` hook, and mngr dropped the subagent's record at that hook, so the agent read `WAITING` with no background task for up to about a second. A background subagent that ended by itself now stays in `background_tasks`, and the agent `RUNNING_BACKGROUND`, until the follow-up turn starts; the agent then reads `RUNNING` through that turn. A subagent that a Ctrl+C or a failure stopped still leaves at once, now with a `mngr/activity` event, so `mngr observe` reads the agent again. Existing agents get this with `mngr upgrade <name>`.

Two cases can still read `WAITING` before the follow-up turn: a subagent that ends while another top-level turn runs, when mngr reads the run marker in the 30 ms or so between that turn and the follow-up turn; and one that ends after a top-level run that did not end with an end-of-turn `Stop` (a failed turn, a `/compact`, a `!` shell command).

Grok release tests no longer assume that mngr has recorded a turn once its prompt is submitted. Grok can run a prompt's `UserPromptSubmit` hook before it writes the prompt's run marker, and mngr then records the turn at its next reading of the marker, up to about a second later; until then it refuses Ctrl+C as `grok is idle`. Nine tests now wait for the turn's record, or for a failed turn's `StopFailure` hook.

The background-subagent wake-turn release test is no longer marked flaky: it requires that the agent never reads `WAITING` before the follow-up turn ends. A new release test covers a Ctrl+C in the `Stop` hook of a turn that left a background subagent.

## 2026-12-08

Two grok release tests no longer fail on timing, and the docs say what grok does with a `Task` call's line.

- Grok's transcript does not always hold a `Task` call's line while its subagent runs: grok 2.0.13 writes it before the subagent starts in some runs and only as the subagent ends in others. The subagent release test required the line to be absent, and failed whenever grok had written it. It now requires what mngr promises either way: the call is in the common transcript, once, while the subagent runs.

- The tool-result contract test required each top-level call's result directly after the step that made the call. A subagent's own steps can land between its `Task` call and that call's result, so the test now reads the order within the root session's lane.

- The background-subagent wake-turn release test is marked flaky: grok can end the subagent's session before the wake turn's marker is written.

## 2026-12-08

A grok agent's `config.toml` sets each grok setting under which mngr cannot create, message or read the agent: `[ui] multiline_default = false`, `compact_mode = false`, `screen_mode = "fullscreen"`, `follow_up_behavior = "queue"`, `combine_queued_prompts = false` and `default_selected_permission = "allow_once"`, `[keys] vim = "off"`, `[hints] new_session_worktree_mode = "never"` and `[sandbox] profile = "off"`. The agent's `memory` field also sets `[memory_v2] enabled`, which grok reads before `[memory] enabled`. A `managed_config.toml` in the grok home cannot change these; `settings_overrides` can, with the table merged in `__mngr_merge`.

The launch removes `AGENT_CLI_EXIT_ON_COMPLETION`, which quits grok after a turn, and the `GROK_*` variables that override the settings mngr writes: `GROK_PROMPT_SUGGESTIONS`, `GROK_REMOTE_CONTROL`, `GROK_CLOUD_AGENTS`, `GROK_SHARED_DAEMON`, `GROK_SHARED_DAEMON_KEEP_ALIVE`, `GROK_MEMORY`, `GROK_DEFAULT_SELECTED_PERMISSION`, `GROK_SANDBOX`, `GROK_DOUBLE_PRESS_MS` and `GROK_DEFAULT_PERMISSION_MODE`. An existing agent picks up both on `mngr create <name> --reuse --update`.

A grok agent's `config.toml` sets `[ui] single_ctrl_c_quit = false`, keeping grok's two-press quit: a Ctrl+C that lands on an idle grok just after a turn ends only arms quit, and grok and its background commands keep running. `settings_overrides` can set it to `true` (`"ui" = "extend"` in `__mngr_merge`). An existing agent picks it up on `mngr create <name> --reuse --update`.

A command a grok agent's top-level call starts in the background is recorded in `background_tasks` (`SHELL`, native type `bash`) as soon as the call returns, so one that outlives a turn cancelled with Ctrl+C keeps the agent `RUNNING_BACKGROUND` until it ends; before, the agent read `WAITING` while it ran. The record goes at grok's `task_complete` notification once grok's terminal file for the task no longer reads `status: running`, with a `mngr/activity` event, so `mngr observe` reports the agent `WAITING` at once. Existing agents get this with `mngr upgrade <name>`.

A grok agent's transcript shows a tool call within about a second of its tool starting, instead of once the next message arrives or the turn ends. mngr registers grok's `PreToolUse` hook for this: grok writes a call into its transcript before that hook runs, and only as the tool ends without one. The text of a message that calls a tool follows when the tool ends, as an agent step whose `extra.tool_call_ids` names the call, and the call is in one step, not two.

A `Task` call appears as its subagent starts, taken from grok's `PreToolUse` hook, since grok takes the call's line out of its transcript while the subagent runs. The subagent's session and type are on the call's result (`extra.subagent_session_id`, `extra.subagent_type`), not on the call.

A submitted prompt is a user step within about a second of grok's `UserPromptSubmit` hook, holding the prompt as that hook gives it, instead of once grok writes the prompt into its own transcript, which for a turn with no tool call is as the turn ends. The model's last message before it appears once the prompt is submitted, and a cancelled turn whose end grok reports after that submission, as with a message queued behind it, ends on an empty agent step after the prompt's step.

A call grok did not run has a result with no `content`: `is_error` and `is_permission_denied` for one a permission rule denied, `is_error` and `is_result_missing` for one still without a result when its turn's next message arrives, as after a `PreToolUse` hook refuses it. Grok gives the reason to the model and to no hook, so the transcript has none.

A turn cancelled while a tool ran carries its `finish_reason` on an empty agent step.

## 2026-12-07

A grok agent's `config.toml` sets `[ui] cancel_subagents_on_turn_cancel = "always_stop"` instead of `"always_continue"`, so a Ctrl+C pressed through mngr stops the agent's running subagents with the turn, including a background subagent an earlier turn started, and the agent reads `WAITING` once the turn ends. Before, a subagent kept running, and one the cancelled turn had started kept the agent `RUNNING` until it ended and grok's follow-up turn finished. Background commands keep running, and a send-now still leaves subagents running. `settings_overrides` can set the key back (`"ui" = "extend"` in `__mngr_merge`). An existing agent keeps its `config.toml` until `mngr create <name> --reuse --update`.

mngr presses Ctrl+C into a grok turn that waits on a background task's output, so Studio's stop button and `send_key_chord_to_agents` can stop it. Grok hides its `Ctrl+c:cancel` hint there, and mngr no longer requires it. The turn ends as cancelled and the task keeps running; a message queued there runs at once. mngr still refuses Ctrl+C while no top-level turn is in flight, while grok shows `press again to quit`, while the composer holds text, on the login, folder-trust, consent or paywall screen, and when it cannot read grok's pane.

A grok agent's transcript now has the result of each tool call grok runs in its top-level session: an observation record right after the step that made the call, from grok's `PostToolUse` and `PostToolUseFailure` hooks. Its `content` is the result's text, such as a `Shell` command's output and exit code, and its `extra` holds `is_error`, `is_truncated`, `duration_ms` and a command's `exit_code`. A user step is timed when its prompt was submitted, not when mngr read it.

The `Task` call that starts a subagent links to it by the session id grok reports in that call's result, so two subagents started together are told apart, and a call made through `CallDynamicTool` appears as the tool it names, as grok's own models call `Task` and `AwaitShell`.

`mngr message` to a grok agent whose last turn since mngr started it failed with `rate_limit` (as at the account's usage limit), and which shows no composer (as on grok's usage-limit card), fails at once with `grok's last turn hit a rate limit (as at the account's usage limit) and grok shows no composer; answer what grok shows in the agent's terminal` instead of timing out after 30 seconds. Once the composer is back, messages are sent again.

The grok plugin is tested with Grok Build 2.0.13 in place of 2.0.9: the release tests install it, and the screen, hook, transcript and status-line fixtures are recorded from it. After a `/compact`, 2.0.13 writes the prompt before the compaction into its transcript again when the next prompt is submitted; `mngr transcript` shows it as a system step ahead of that prompt. The README describes signing in to 2.x through Cursor.

`mngr start` waits for a grok agent's SessionStart hook, so a grok that exits at launch, which leaves its pane dead, makes `mngr start` exit 1 and list the agent under `failed_agents` instead of reporting it started.

## 2026-12-06

The grok plugin runs Grok Build 2.x (xAI's `unified` channel) in place of 1.x, tested with 2.0.9.

- **Install.** A missing `grok` is installed with xAI's unified installer, and a pinned `version` is compared with grok's own version in `grok --version`. `mngr create` refuses a Grok Build 1.x in one line: ``mngr needs Grok Build 2.x, but `grok --version` reports 1.0.100; install 2.x with `curl -fsSL https://x.ai/cli/unified/install.sh | bash`.``

- **State.** A top-level turn lasts while grok keeps its session's run marker, so `/compact`, grok's follow-up turn after a background task and a `!` shell command of more than about a second read RUNNING. `turn_end` comes from grok's `Stop`, `StopFailure` and `StopCancelled` hooks and is null after a run that ends with none of them.

- **Sessions.** Sessions are read from 2.x's store, `agent-host/sessions`. A clone or an adopting agent resumes its copied session under the source's session id, in its own work dir. `mngr destroy` preserves `agent-host/sessions` and `agent-host/projects`. If grok exits before its session starts, the agent reads DONE and keeps its session; the launch no longer starts a fresh session in its place.

- **Transcript.** `mngr transcript` is built from 2.x's transcript files and mngr's hooks. Those files hold no tool results, no separate reasoning and no times, so there are no observation records, and a step's `timestamp` is when mngr read its line.

- **Model state, config and keys.** `model_state.json` names a model defined in `config.toml` by its alias. Every agent's `config.toml` turns off Remote Control, cloud agents and the daemon grok windows can share. mngr no longer refuses Ctrl+O, or `1` on a permission card.

- **An agent created on Grok Build 1.x.** Once grok is 2.x, `mngr upgrade <name>` restarts the agent onto its session, which grok imports under the same session id. With only one of the two done, mngr does not track its turns.

- **Removed.** The `events/grok/hook_failures` events, and `grok_config.compute_session_bucket_name`, `SessionBucketNameError` and `parse_launch_env_work_dir`. `grok_sessions.list_local_root_session_dirs` and `find_local_session_dir` return directories of the 2.x store, which hold no transcript.

## 2026-12-03

The release test `test_grok_agent_keeps_its_state_and_pid_after_grok_re_executes_itself` is marked flaky: on Linux runners it intermittently times out waiting for grok to re-execute itself with `--minimal` after `/minimal`.

## 2026-12-02

A grok agent keeps reading RUNNING or WAITING, with its main process id, after grok re-executes itself in place, as it does to switch screen mode (`/minimal`, `/fullscreen`) under `GROK_SCREEN_MODE_SWITCH=exec`. Linux then lists an npm-installed grok as `grok-native`, the file it runs from, and macOS can list it by its path; the agent read DONE, and `mngr message` refused it as not running.

Programs on a grok agent's host can locate its sessions and pin a grok home without reading the plugin's private layout. `grok_sessions.list_local_root_session_dirs` returns each top-level session's directory in the order the agent opened them, preferring the bucket of the agent's work dir when a session is in several, and `find_local_session_dir` finds any session's directory, such as a subagent's child session. `grok_config.PROCESS_STARTED_MARKER_FILENAME` names the marker the launch script touches each time it starts grok. `grok_config.write_pinned_grok_home_config` writes mngr's agent pins into a grok home's `config.toml` for grok runs outside an agent, with approval prompts on, keeping the keys mngr does not pin, consent answers included, and the file's comments and layout. The README describes them.

mngr no longer refuses grok's send-now keys: `press_key_chord`, which `send_key_chord_to_agents` calls, presses Ctrl+Enter, and Enter while grok's footer shows `Enter:send now`, like any other key. Enter on an empty composer under a queued message ends the running turn, also one waiting on a background task's output, and runs the queued message at once, while background commands keep running. The agent reads RUNNING straight through to the queued message's turn.

The README states how grok takes what is sent during a turn, and release tests pin it against the pinned grok: a message sent while the turn waits on a foreground subagent or on a background task's output is queued and runs after the turn; `/compact` is queued and compacts once the turn ends; `/model` switches the model at once, for the rest of the turn too.

grok agents record their model and effort in `$MNGR_AGENT_STATE_DIR/model_state.json`, as `{"model": "<model id>", "effort": "<effort level>" | null, "fast": false}`. mngr installs a silent status-line command, `commands/grok_statusline.py`, and registers it as `[ui.status_line]` in the agent's `config.toml`; grok runs it when its session starts and within about a second of a `/model` or `/effort` switch, and it rewrites the file only when its content changes. A nested grok run inside the agent writes nothing, and a grok home pinned with `grok_config.write_pinned_grok_home_config` gets no status-line command. `mngr message` confirms a `/model` (or `/m`) or `/effort` once it changes the file, instead of reporting it sent with a warning after the 15-second wait for a slash command that leaves no evidence. A `settings_overrides` that sets its own `[ui.status_line]` replaces mngr's command and stops the file being written; one that leaves out `type` or `command` now needs `"ui.status_line" = "assign"` in `__mngr_merge`. `mngr upgrade` installs the command in an agent an older mngr created but leaves its `config.toml` as it is, so that agent writes no `model_state.json` until `mngr create <name> --reuse --update`.

## 2026-12-01

grok agents no longer write `plugin/grok/background_tasks.json`, the copy of each root end-of-turn `Stop`'s `backgroundTasks` that nothing read. The `background_tasks/task-<id>` records that `mngr list` publishes as `background_tasks` are unchanged. An agent created before this change keeps writing the file until `mngr upgrade <name>` or `mngr create <name> --reuse --update`, and both leave the last copy in place.

## 2026-11-24

`test_press_key_chord_returns_once_grok_reports_the_cancelled_turn_s_end_after_going_idle` no longer fails intermittently with `assert 'event=stop_cancelled' in ...`. Its scripted pane runs grok's StopCancelled hook in the background, and `press_key_chord` correctly returns once that hook removes the cancelled turn's record. The hook writes its log line only after that, so the test could read the log first. The test now waits for the background hook run to exit before it reads the hook log. Test-only change; the grok agent behaves as before.

`mngr upgrade` covers grok agents. It rewrites mngr's `commands/` scripts and shared shell libraries, and mngr's hooks file (`hooks/mngr.json`) and hook handler in the agent's grok home; the common-transcript scripts are rewritten only where the agent has them. `config.toml`, the launch settings, the role, the session and every other file stay as they are. An idle agent restarts and resumes its session.

- An agent whose launch command does not run `commands/grok_launch.sh` is skipped as unsupported until `mngr create NAME --reuse --update` re-creates it.

- The upgrade is `ready` once grok's SessionStart hook runs in the restarted agent; otherwise it fails at `ready`, naming the screen grok shows instead (login, consent notice, folder trust, paywall) when there is one.

## 2026-11-19

grok agents record how each root turn ended, which mngr publishes as `turn_end`: `COMPLETED` (`end_turn`) at the turn's `turn_completed{end_turn}`, `FAILED` at `StopFailure` with the payload's `error`, and `INTERRUPTED` at `StopCancelled` with its `reason` (`user_interrupt` for a Ctrl+C, including one during a stop hook). Each writes only when its `promptId` is the agent's latest root prompt, the last line of `plugin/grok/submissions.log`, so a late report for an older turn records nothing, and neither does a bash-mode `!` command, interrupted or not. A new root prompt removes `turn_end`. The transcript streamer now passes the turn's stop reason to `grok_hook.py --turn-completed`, and the hook log notes each write as `turn_end:<KIND>` and each skip as `turn_end:skipped-not-latest-prompt`. A root prompt's `submissions.log` line no longer runs onto a last line that an interrupted write left unfinished.

## 2026-11-18

The outcome grok's hook appends to `logs/grok_hooks.log` reads `background_tasks=N` where it read `leases=N`, and the hook's constants are `BACKGROUND_TASK_DIRNAME`, `BACKGROUND_TASK_NAME_PREFIX`, `BACKGROUND_TASK_KIND_BY_TASK_TYPE` and `OTHER_BACKGROUND_TASK_KIND`. `grok_background_tasks.sh` sources `mngr_background_task_lib.sh` and calls `mngr_background_task_any_recent` for its heartbeat, following mngr's rename of its work-lease library. The README names the setting `HOOK_BACKGROUND_TASK_KEEPALIVE_SECONDS`, renamed from `HOOK_WORK_LEASE_TTL_SECONDS`. The records the hook writes are unchanged.

## 2026-11-17

grok's hook records each background task grok lists in flight under the agent's `background_tasks/` directory, which replaces `leases/`, as `seen:<now> kind:<KIND> native_type:<type>`, where the type is grok's own task `type`, kept exactly, and the kind is what it maps to: `shell` is `SHELL`, `subagent` is `SUBAGENT`, `monitor` is `MONITOR`, any other type is `OTHER`. `mngr list` shows them as `background_tasks`. A record carries no deadline: it stays until a later `Stop` no longer lists its task, its subagent ends, or a top-level session starts or ends. `HOOK_WORK_LEASE_TTL_SECONDS` now only bounds how long after a record was last seen it keeps the agent's activity clock fresh. An agent created on an earlier version keeps its own hooks, which write under `leases/`: mngr no longer reads those records, so it never reads `RUNNING_BACKGROUND`. The binary-contract tests pin the kind and native type against the pinned grok.

## 2026-11-11

Fixed: a host no longer idle-stops itself out from under an agent that is working.

An agent's activity file was refreshed only while a turn was in progress. An agent whose turn ended with work it started still running has no turn marker -- that is what `RUNNING_BACKGROUND` means -- so nothing refreshed the file, and the host's idle watcher saw an agent that had gone quiet. Every provider defaults to a 800-second idle timeout, so against a four-hour lease a host could stop itself about thirteen minutes into work that had hours left to run. The same stale file is what `mngr ls` reported as `idle_seconds`, so a listing showed an agent idling for hours beside a state saying it was working.

Work outstanding past a turn now counts as activity, so the host stays up for it and the idle time reads as zero. Only agents created from this version report it: the activity tracker and the work-lease library are both written into an agent's own area when the agent is made.

`HOOK_WORK_LEASE_TTL_SECONDS` now sets how long the work leases the hook handler writes hold for, the way it already did for claude; the handler had a fixed 4 hours that nothing could change. The default is now 24 hours, the same one claude's turn-end hook uses, and a value that is not a positive count of seconds is ignored rather than used to write a lease that is expired on arrival.

The README's Lifecycle section says the same: a lease nothing ends sooner expires a day after the last `Stop` that listed its task, or `HOOK_WORK_LEASE_TTL_SECONDS` after it for an agent whose environment sets that.

## 2026-11-09

Test-only (MIND-182): `test_ratchets.py` declares `pytest.mark.ratchet_scan(_DIR)` in place of the unused `xdist_group` marker, so this project's ratchet tests load their file scan during pytest setup instead of inside the first ratchet test's 10s timeout.

## 2026-11-05

Fixed: a grok agent now reports mngr's new `RUNNING_BACKGROUND` state while the work its turn left running is still outstanding, rather than `WAITING`.

grok reports its in-flight work on every end-of-turn `Stop`, but mngr kept only the subagents from that snapshot and discarded every other kind. A turn that ended with a background shell command running therefore read `WAITING` -- indistinguishable from an agent waiting on you -- right up until the command finished and woke it. The turn-end hook now declares one work lease per in-flight task whatever its kind, so that agent reads `RUNNING_BACKGROUND` and `mngr ls` names the work holding it.

A background subagent used to be covered a different way, by holding the turn marker open, so such an agent reported `RUNNING` as though a turn were in progress. It is leased like any other background work now and reports `RUNNING_BACKGROUND`, which says what is actually true: the turn has ended and something other than you will move the agent next. A subagent still running inside a turn keeps the marker open exactly as before.

A lease ends when its work does -- when the task is absent from the next turn's snapshot, when a subagent ends, fails or is cancelled, or when the session ends -- and otherwise expires on its own deadline. A permission dialog a background subagent is waiting on still outranks the work it left running, so such an agent reports `WAITING` on you rather than `RUNNING_BACKGROUND`.

The grok binary-contract release tests and five grok e2e release tests (a send while busy, a tool call, a subagent, a restart, clone and adoption) are marked `harness_internals(harness="grok")`, so `-m "release and harness_internals(harness='grok')"` runs every release test that pins a grok internal mngr reads.

The grok binary-contract release test for a background subagent now checks that the agent reports `RUNNING_BACKGROUND`, with a lease naming the subagent, once the turn that spawned it ends, `RUNNING` again from the subagent's end through its wake turn, and `WAITING` once that turn ends; it had still expected the turn marker to stay on throughout, which stopped being true when background subagents moved to work leases.

The README's Lifecycle section describes the same: a background subagent or background shell a turn leaves running makes the agent `RUNNING_BACKGROUND` through a work lease, and only a subagent running inside a turn keeps it `RUNNING`. A permission card such a background subagent shows once that turn has ended leaves the agent `RUNNING_BACKGROUND`, and `waiting_reason` reads `PERMISSIONS` only for a card open during a turn.

## 2026-11-03

New package `imbue-mngr-grok`: the `grok` agent type, which runs xAI's Grok Build CLI (`grok`) as an mngr agent, configured under `[agent_types.grok]`. It is tested with Grok Build 1.0.62; the README documents every field and behaviour.

- Lifecycle: mngr's hooks in the agent's own grok home mark the agent RUNNING from a prompt's submission until grok records that turn's `turn_completed`, and while any subagent runs; the transcripts are flushed before the agent reports WAITING (a turn cancelled with Ctrl+C can report WAITING first, at grok's `StopCancelled` hook), a turn grok ends without reporting it (such as one cancelled with Ctrl+C before its first reply, whose prompt grok puts back in the input box) ends at grok's idle notification about a minute later, or, when mngr pressed that Ctrl+C while only one top-level session had a turn running, as soon as mngr has cleared what grok put back (5 seconds after the press when grok first shows the input box empty), and `mngr list` shows a `waiting_reason` (`PERMISSIONS` while a permission card is open). mngr finds a running agent by its `grok` process, also in batched remote listings.

- Messages: a message sent while grok is busy is queued by grok, and `mngr message` confirms it from evidence that names that message, or, for a slash command that starts a session such as `/new`, from that session's start; a message starting with `!`, which grok runs as a shell command without firing a hook, is reported sent after a short wait, with a warning. mngr never types into grok's login, folder-trust, consent or paywall screens or a permission card, and fails with an error naming the screen instead (a `mngr create --reuse --update` stopped by one at startup keeps the agent); it refuses key presses that would save always-approve, cut a turn short or quit grok, and presses Ctrl+C only to cancel a running top-level turn with an empty composer, then, when only one top-level session has a turn running, waits up to 5 seconds for grok to end it; a turn grok drops instead (one cancelled before its first reply) mngr ends itself, at once after clearing what grok put back in the input box (the prompt, or its `[Pasted: N lines]` chip) or at the 5-second mark when grok first shows the input box empty, and fails the press, leaving the turn recorded (the agent reads RUNNING), when that clear or mngr's end of the turn does not take. The cancel leaves background subagents running.

- Sign-in: with `share_auth` (on by default) every agent uses the user's grok credential through `GROK_AUTH_PATH`; `XAI_API_KEY` also works, and a remote host needs its own `grok login --device-auth`. With `share_auth = false` no stored login reaches the agent, which then needs `XAI_API_KEY`; without it the create fails on grok's login screen.

- Isolation: each agent has its own `GROK_HOME`, and by default (`isolate_from_claude_config`) grok imports none of the user's Claude Code or Cursor configuration; the user's Claude `permissions.deny` rules still apply.

- Folder trust: mngr records grok's trust for the work dir before launch, only with consent (an existing grant, `--yes`, `auto_dismiss_dialogs_at_startup`, or an interactive prompt; otherwise the create fails), and writes a new grant to the user's own trust store.

- Privacy: grok's telemetry and analytics follow grok's defaults and the xAI account's settings; mngr turns off codebase upload and workspace teleport. Every agent's config records grok's privacy banner as acknowledged. Grok's memory stays off unless `memory = true`.

- Sessions: `mngr stop` and `mngr start` resume the agent's session; `--from` and `--adopt` copy a session in and fork it; `mngr destroy` preserves the transcripts and sessions under `preserved/`.

- Installation and updates: provisioning installs `@xai-official/grok` with npm when it is missing and fails unless the installed `grok --version` runs, fails early when `grok --version` reports another program (such as the community `grok-cli`), `version` pins and verifies a version (`version_mismatch = WARN` only warns on a mismatch), and grok's own updater stays off unless `update_policy` is `AUTO` (or `ASK`, which behaves like it).

- Configuration: `model`, `reasoning_effort`, a role from `append_system_prompt` and `output_style` (passed with `--rules`), `auto_allow_permissions`, and `settings_overrides`, a patch onto the agent's `config.toml` whose `[permission]` table is the agent's permission policy.

Grok agents no longer turn off grok's telemetry, trace upload, analytics, feedback and campaigns: they follow grok's defaults and the xAI account's settings, as the other agent types' CLIs follow theirs. The `pin_privacy_settings` field is gone, and so are the agent's `requirements.toml` and `GROK_MANAGED_CONFIG=0`, which only existed to enforce those pins. mngr still turns off grok's codebase upload and workspace teleport.
