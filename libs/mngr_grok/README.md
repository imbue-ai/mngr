# imbue-mngr-grok

The `grok` agent type for [`mngr`](https://pypi.org/project/imbue-mngr/): it runs xAI's [Grok Build](https://github.com/xai-org/grok-build) CLI (`grok`) 2.x as an agent that mngr can monitor, message, transcript, stop and resume, clone, adopt and upgrade.

It runs Grok Build's own agent, with its tools and subagents. To use Grok models in another harness, use the `opencode` or `pi-coding` agent type with your xAI credential.

## Install

```bash
uv tool install imbue-mngr --with imbue-mngr-grok   # or, on an existing install: mngr plugin add imbue-mngr-grok
curl -fsSL https://x.ai/cli/unified/install.sh | bash
grok --version    # grok 2.0.13 (<build hash>, public <version>) [unified]
```

- **Supported.** Grok Build 2.x (xAI's `unified` channel), tested with 2.0.13. Nothing is pinned by default; `version = "2.0.13"` installs and enforces that version.
- **`mngr create` refuses Grok Build 1.x** with one line: ``mngr needs Grok Build 2.x, but `grok --version` reports 1.0.100; install 2.x with `curl -fsSL https://x.ai/cli/unified/install.sh | bash`.``
  - The installer replaces a grok that xAI's 1.x installer put in place. It leaves one that npm installed, which can stay first on `PATH`: remove it with `npm uninstall -g @xai-official/grok`.
  - The agent the create had begun stays listed, stopped: run `mngr destroy <name>`, install 2.x, and create again.
- **Another program named `grok`**, such as the community `grok-cli` (`superagent-ai/grok-cli`), is refused the same way: `grok --version` has to print Grok Build's version line, `grok X.Y.Z (<build hash>, …)`.
- **`check_installation = false`** turns off both checks and the install of a missing grok.
- **A missing `grok`** is installed with xAI's installer under `env -u GROK_HOME` (`bash -s <version>` when `version` is set): on a local host after you confirm or with `mngr create --yes`, on a remote host when `is_remote_agent_installation_allowed` is true (the default). The create fails unless `~/.local/bin/grok --version` then runs.
- **The installer** keeps the build in `~/.grok/downloads`, unpacks its runtime (about 400 MB) into `~/.grok/runtime`, links `grok` and `agent` in `~/.grok/bin` and `~/.local/bin`, selects the `unified` channel in `~/.grok/config.toml`, and adds `~/.local/bin` to `PATH` in your shell's startup file when it is not there.
- **Runtime.** Agents and your own grok of the same version share `~/.grok/runtime`. A grok that finds no runtime there unpacks it at its first start.
- **Host.** `python3` 3.9 or newer and git 2.13 or newer.

## Sign in

- **Shared login (default, `share_auth = true`).** Each agent's `GROK_AUTH_PATH` points at your credential file (`$GROK_AUTH_PATH`, else `${GROK_HOME:-~/.grok}/auth.json`): one `grok login` signs in every agent on the host, and token refreshes are shared. A `GROK_AUTH_PATH` in the agent's environment wins.
- **API key.** `mngr create my-agent grok --pass-env XAI_API_KEY`. A stored login takes precedence over the key; set `share_auth = false` to use the key while logged in.
- **`share_auth = false`.** No stored login reaches the agent, neither your credential file nor a `GROK_AUTH_PATH` in its environment. Without `XAI_API_KEY`, grok starts on its login screen and the create fails.
- **No credential.** Grok calls your browser with a sign-in page as it starts and waits for the sign-in. The create fails on that login screen and says how to sign in.
- **Remote hosts.** The shared credential is the remote user's `~/.grok/auth.json`, not your local one: run `grok login --device-auth` there once, or pass `XAI_API_KEY`.
- **Accounts.** Grok Build 2.x signs in through Cursor (`Sign in with Cursor`). The one free account tried showed no paywall and offered one model; once its usage limit was reached, each turn failed with `rate_limit` (`You've hit your usage limit Get Cursor Pro for more Agent usage, …`) and grok showed its usage-limit card (`Upgrade to Pro`, `View Usage`, `View Pricing`, `Try Again`) in place of the composer. The paywall mngr recognises is the one Grok Build 1.0.62 showed.

## Use

```bash
mngr create my-agent grok
mngr message my-agent -m "Summarize the open TODOs in src/"
mngr transcript my-agent
```

Arguments after `--` are passed to `grok`.

## Configure

Define a variant in your mngr config (`mngr config edit`):

```toml
[agent_types.grok_reviewer]
parent_type = "grok"
model = "grok-4.6"

[agent_types.grok_reviewer.settings_overrides.permission]
allow = ["Bash(git *)", "Read(src/**)"]
deny = ["Bash(rm *)"]
```

`settings_overrides` is a patch onto the `config.toml` mngr renders for the agent. A bare key assigns, and mngr refuses an assignment that would drop a table it writes; declare a merge in `__mngr_merge` instead (see mngr's config README):

```toml
[agent_types.grok_reviewer.settings_overrides.ui]
prompt_suggestions = true
[agent_types.grok_reviewer.settings_overrides.__mngr_merge]
"ui" = "extend"   # keeps the permission_mode mngr writes
```

Configuration is rendered when the agent is created. `mngr create <name> --reuse --update` renders it again; `mngr upgrade` leaves it as it is.

### Fields

- `command` (default `"grok"`): the command that runs Grok Build; it may carry a launcher prefix. `cli_args` and the arguments after `--` follow it.
- `model` (default unset): launches grok with `-m <model>`. Unset keeps the account's default, or the model chosen in the agent with `/model`.
- `reasoning_effort` (default unset): launches grok with `--reasoning-effort <value>`. Unset keeps grok's default, or the effort chosen in the agent.
- `append_system_prompt` (default `[]`) and `output_style` (default unset): the agent's role, joined in that order and passed with `--rules`. `output_style` names a file in the work dir's `.agents/output-styles/` by its `name:` frontmatter. The role is limited to 100,000 bytes.
- `auto_allow_permissions` (default `false`): true makes grok approve every tool call (`[ui] permission_mode = "always-approve"`); deny rules still apply. False writes the mode as `"ask"`.
- `auto_dismiss_dialogs_at_startup` (default `false`): trust the work dir for grok without asking (see [Folder trust](#folder-trust)).
- `settings_overrides` (default `{}`): folded last onto the agent's `config.toml`; layers from several config scopes accumulate. Its `[permission]` table (`allow`, `ask`, `deny`) is the agent's permission policy.
- `version` (default unset): the grok version to install. Provisioning compares it with grok's own version in `grok --version`, per `version_mismatch`.
- `version_mismatch` (default `ERROR`): `ERROR` fails the create when the installed grok is not the pinned `version`; `WARN` logs a warning and continues.
- `update_policy` (default unset, which means `NEVER`): `NEVER` sets `GROK_DISABLE_AUTOUPDATER=1` (unless the agent's environment sets it) and `[cli] auto_update = false`. `AUTO` leaves grok's updater on; `ASK` behaves like `AUTO`.
- `emit_common_transcript` (default `true`): emit the transcript `mngr transcript` reads.
- `check_installation` (default `true`): see [Install](#install).
- `share_auth` (default `true`): see [Sign in](#sign-in).
- `isolate_from_claude_config` (default `true`): see [Claude Code isolation](#claude-code-isolation).
- `memory` (default `false`): see [Settings mngr turns off](#settings-mngr-turns-off).
- `preserve_on_destroy` (default `true`): see [Sessions](#sessions).

## How a grok agent behaves

Each agent has its own `GROK_HOME`, `$MNGR_AGENT_STATE_DIR/plugin/grok/home`. Your own `~/.grok` configuration (MCP servers, skills, rules, hooks) is not carried in. What is: your folder-trust grant for the work dir and, under `share_auth`, your credential and the xAI notices you accepted.

### States

- **RUNNING**: a top-level session has a run in progress, or a subagent runs that no end-of-turn `Stop` has listed as background work. A run is a prompt's turn (through any continuation by a blocking `Stop` hook), grok's follow-up turn after a background task ends, a `/compact`, or a `!` shell command that mngr saw (see Timing).
- **RUNNING_BACKGROUND**: no run is in progress, and background work is in flight: work the last end-of-turn `Stop` listed, or a command a top-level call started in the background since, such as one a Ctrl+C left running. A background subagent that ended by itself counts until grok's follow-up turn starts.
- **WAITING**: neither.

Timing:

- The state follows [grok's run marker](#what-mngr-reads-from-grok) and shows a turn's end within about a second.
- Grok writes a prompt's marker at about the time it starts the prompt's `UserPromptSubmit` hooks, in no fixed order. Where mngr's hook runs before the marker is there, as can happen on a loaded host, the agent reads RUNNING from mngr's next reading of the marker, within about a second.
- Grok runs no hook for a `!` shell command, so mngr sees its run only at the once-a-second reading of the marker. A command that ends within a second usually goes unseen: the state and `turn_end` stay as they were.
- mngr flushes the transcript before it reports a turn's end, except where one of grok's hooks ends the turn first, as after a Ctrl+C.
- A background subagent's end, unless a Ctrl+C stopped it, leads into grok's follow-up turn. Grok marks that turn's run within a few milliseconds of the subagent's `SessionEnd`, before or after it. The agent stays RUNNING_BACKGROUND until mngr reads that marker, within about a second, and then reads RUNNING through the follow-up turn. Two cases can read WAITING in between:
  - The subagent ended while another top-level turn ran: grok marks the follow-up turn about 30 ms after that turn's marker goes, and a reading of the marker in between shows WAITING until the next one.
  - The last top-level run before the subagent's end did not end with an end-of-turn `Stop` (a failed turn, a `/compact`, a `!` shell command that mngr saw): the agent reads WAITING from the subagent's end until mngr's next reading of the marker.
- A background subagent that a Ctrl+C stopped leads into no follow-up turn, and the agent reads WAITING once the cancelled turn has ended.
- A background shell's end leads into grok's follow-up turn too. Grok marks that turn's run within about half a second of its `task_complete` notification, before or after it; where mngr's hook for that notification runs before the marker is there, the agent reads WAITING until mngr's next reading of the marker, within about a second. After a Ctrl+C, grok starts none for a command the cancelled turn started unless a later turn's `Stop` listed it, and the agent reads WAITING once the command ends.
- A permission card that a background subagent shows leaves the agent RUNNING_BACKGROUND.
- A background task last seen within the past day (or within `HOOK_BACKGROUND_TASK_KEEPALIVE_SECONDS`, where the agent's environment sets it) keeps the agent active, and so its host from idling out.

`mngr list` also shows:

- `background_tasks`: each task with its `kind` (`SHELL`, or `SUBAGENT`, which is also how grok lists a workflow run), grok's own task type as `native_type` (`shell` from a `Stop`, `bash` from the call that started the command), and the time of the `Stop` that listed it, or of the call that started it, as `last_seen_at`. A task stays listed until a later end-of-turn `Stop` leaves it out, a `task_complete` notification finds its [terminal file](#what-mngr-reads-from-grok) no longer `running`, or a top-level session starts or ends. A subagent that a Ctrl+C or a failure stopped leaves the list at once, and one that ended by itself when grok's follow-up turn starts. It never expires by age.
- `turn_end`, how the last top-level turn ended:
  - `COMPLETED` (native type `end_turn`), from the turn's end-of-turn `Stop` hook;
  - `FAILED`, with the `StopFailure` hook's `error`;
  - `INTERRUPTED`, with the `StopCancelled` hook's `reason` (`user_interrupt` for a Ctrl+C);
  - null while a run is in progress, and after a run that ends with none of those hooks: a turn cut by a send-now, a turn cancelled while grok still ran its `UserPromptSubmit` hooks, the turn of a grok that was killed, a `/compact`, a `!` shell command that mngr saw.
- `waiting_reason`: `PERMISSIONS` while a permission card is open during a turn, `END_OF_TURN` otherwise. The batched listings of the Modal and VPS providers show an agent waiting on a permission card as RUNNING.

### Messages

- **While grok is busy**, grok queues the message and runs it after the current turn, also while that turn waits on a foreground subagent or on a background task's output. `mngr message` succeeds once the queued row or the prompt's submission names the message.
- **Slash commands** are confirmed the same way; one that starts a session, such as `/new`, once that session starts; `/model` (or `/m`) and `/effort` once [`model_state.json`](#model-state) changes.
- **No evidence.** A command that leaves none, such as a `/model` naming the model in use, is reported sent after a short wait, with a warning. So is a message starting with `!`, which grok runs in its shell mode with no hook.
- **During a turn**, `/compact` is queued and compacts once the turn ends; `/model` switches the model at once, for the rest of that turn too.
- **Enter** is pressed again only while grok's footer shows the text still in the composer.
- **Other screens.** mngr types only into the session composer. On the login, folder-trust, consent or paywall screen, or a permission card, `mngr create` and `mngr message` fail with an error that names the screen and how to clear it. A create that fails this way removes a new agent and keeps one it updates (`--reuse --update`).
- **Refused commands.** `mngr message` refuses `/multiline` (`/ml`), `/compact-mode`, `/minimal`, `/vim-mode` and `/settings` (`/config`, `/preferences`, `/prefs`), in any letter case: mngr cannot drive grok in the mode they switch to. Run them from `mngr connect`, and switch the mode back off before mngr sends again.
- **Usage limit.** When the last turn since mngr started the agent failed with `rate_limit` (`turn_end` `FAILED`) and grok shows no composer, as on its usage-limit card, `mngr message` fails at once. Once the composer is back, messages are sent again.

### Keys

mngr refuses to press:

- **Shift+Tab**: it cycles grok's mode, and grok saves the permission mode it lands on, always-approve included, to the agent's `config.toml`.
- **Ctrl+Q** and **Ctrl+D**: two presses quit grok. `mngr stop` stops the agent.
- **Enter on a permission card** while its always-approve option is selected.
- **Any key on the login, folder-trust, consent or paywall screen.**
- **Ctrl+C**, unless it cancels a running top-level turn: a turn is in flight (a background subagent does not count), and a fresh look at the pane shows an empty composer and no `press again to quit`.

Every other key is pressed as given. Ctrl+O, for one, makes grok copy its latest reply to the clipboard.

A cancelling Ctrl+C:

- It stops every running subagent, including a background one an earlier turn started. Background commands keep running, and the agent reads RUNNING_BACKGROUND until they end.
- It also cancels a turn waiting on a background task's output. The task keeps running, and a message queued there runs at once.
- Presses are at least 1.5 seconds apart.
- mngr waits up to 5 seconds for the turn to end, and leaves a turn still running for grok to end.
- Grok puts the prompt of a turn cancelled before its first reply back in the input box. mngr clears it, or its `[Pasted: N lines]` chip, with one more Ctrl+C; the press fails when that does not take.
- With turns running in more than one top-level session, mngr cannot tell which one the Ctrl+C reached: the press returns at once and clears nothing.

Enter on an empty composer under a queued message is grok's send-now:

- It ends the running turn, also one waiting on a background task's output, and runs the queued message at once. Background commands and subagents keep running.
- Grok runs no hook for the end of the cut turn, so the agent reads RUNNING on to the queued message's turn.

### Transcript

`mngr transcript` reads a transcript mngr builds from grok's own transcript files and from mngr's hooks.

- **User step**: a submitted prompt, as grok's `UserPromptSubmit` hook gives it, with grok's id for its turn as `extra.prompt_id`, timed when it was submitted. It appears within about a second of that hook, before grok writes the prompt into its own transcript, which for a turn with no tool call is as the turn ends.
- **System step**: text grok itself adds to the conversation as a user message, such as a blocking `Stop` hook's feedback or its instruction for the follow-up turn after a background subagent ends.
- **Agent step**: one message of the model, with its text and its tool calls. A call made through `CallDynamicTool` is the call of the tool it names, with `CallDynamicTool` and its namespace under the call's `extra.called_through`.
  - **A tool call** appears within about a second of its tool starting, before its result.
  - **The text of a message that calls a tool** appears when the tool ends at the earliest, which is when grok writes it. Where the call is already out, the text is an agent step of its own after the call's step, and its `extra.tool_call_ids` names the call.
  - **A message with no tool call** appears once the next message follows it, the next prompt is submitted or its turn ends.
- **Tool result**: an observation record after the step with the call. `source_call_id` names the call, and `extra` holds `tool_name` and `is_error`.
  - **A tool that ran**, from grok's `PostToolUse` or `PostToolUseFailure` hook:
    - `timestamp` is when the hook ran, never earlier than the step with the call.
    - `content` is the result's text: grok's text when grok gave text (a failure's error, or a result over 128 KiB), else the result's text field, such as a `Shell` command's `output_for_prompt` (its output and exit code), else the result as JSON text.
    - `extra` also holds `is_truncated` (grok gave a large result as text), `duration_ms` and a `Shell` command's `exit_code`. `is_error` is set from `PostToolUseFailure`: grok could not dispatch the call, or an MCP tool failed.
  - **A call a permission rule denied**, from grok's `PermissionDenied` hook: `is_error` and `is_permission_denied`, and no `content`.
  - **A call with no result when its turn's next message arrives**: `is_error` and `is_result_missing`, and no `content`. Grok runs none of those hooks for a call a `PreToolUse` hook refused.
  - Grok tells the model why a call was denied or refused, and no hook: the transcript has no reason for either.
  - A call a cancel cut short has no result.
- **The step that ends a turn** carries `extra.finish_reason` in grok's own words (`end_turn`, a cancel's reason such as `user_interrupt`, or a failure's error such as `invalid_request`, with `extra.error_details`) and `metrics` with the turn's token counts.
  - A turn that ends with no message to carry them gets an empty agent step: one that failed or was cancelled before its first reply, or was cancelled while a tool ran. So does a turn whose end grok reports after the next prompt is submitted, as it can for one cancelled with a message queued behind it; that step follows the next prompt's.
  - A turn grok ends with none of its end-of-turn hooks (see `turn_end` under [States](#states)) has no `finish_reason`.
- **Subagent**: its messages are sidechain steps (`extra.is_sidechain`, `extra.parent_session_id`). The `Task` call that started it appears as the subagent starts. Grok's transcript does not always hold that call's line while the subagent runs (in some runs grok writes it only as a foreground subagent ends), so the call comes from grok's `PreToolUse` hook, with the spawn's input as that hook gives it for its arguments, unless mngr read the line first. The call's result names the subagent's session as `extra.subagent_session_id`, the session grok's result for that call names, and its type as `extra.subagent_type` where grok's `SubagentStart` hook for it ran before the result's hook. The result comes as a foreground subagent ends, or as a background one starts.
- **Compaction**: a system step, "Context compaction performed". When the next prompt is submitted, grok writes the prompt before the compaction into its transcript again, which appears as a system step holding that prompt, ahead of the new one.
- **`!` shell command**: a system step, `Run the following command: <command>`, and an agent step with its `Shell` call. Grok writes both when the next prompt is submitted, so they appear then.

It lacks what grok's transcript lacks:

- **Separate reasoning**: there is no `reasoning_content`; the model's reasoning is inside the message text.
- **Times**: a step other than a user step is timed when mngr read its line, within about a second of grok writing it.
- **A subagent's tool calls**: grok writes them without their ids in the subagent file mngr reads, so mngr leaves them and their results out.
- **A call whose tool ends before mngr reads its line**: grok can take that line out as the tool ends and write it again with the next message, so the call and its result appear then.

### Model state

mngr registers its own status-line command in the agent's `config.toml` (`[ui.status_line]`). It prints nothing, so grok shows no status row, and writes `$MNGR_AGENT_STATE_DIR/model_state.json`:

```json
{"model": "<model id>", "effort": "<effort level>", "fast": false}
```

- `model` is the id grok gives its status line. For a model defined in `config.toml`, that is the alias of its `[model.<alias>]` table, not the API id in that table's `model` key.
- `effort` is the reasoning effort in use, or null for a model that offers none.
- The file is written when grok's session starts and within about a second of a `/model` or `/effort` switch, and only when its content changes.
- A `settings_overrides` that sets its own `[ui.status_line]` replaces mngr's command and stops the file being written; one that leaves out `type` or `command` needs `"ui.status_line" = "assign"` in `__mngr_merge`.

### Session title

The same status-line command writes `$MNGR_AGENT_STATE_DIR/status/session_title`, the agent's `session_title` in `mngr list`: the `session_name` grok gives its status line, exactly as grok sends it. That is the session's title as grok shows it:

- from the first prompt, text grok takes from that prompt, until grok replaces it with the title it generates from the conversation;
- after `/rename <title>` (alias `/title`), that title, within about a second and without a turn; grok's title generation then leaves it alone until `/rename --auto`.

The file is written only when grok sends a non-blank name that differs from the file's, and is never removed: a stopped agent keeps its session title, and a new session (`/new`) shows the previous one's until its first prompt or `/rename`. A `settings_overrides` with its own `[ui.status_line]` stops this file being written too.

### Sessions

Grok keeps each session, top-level or a subagent's, in `agent-host/sessions/<session id>` in the agent's grok home.

- **Resume.** mngr chooses the id of each agent's first session. `mngr stop` then `mngr start` resumes the agent's latest session; `/new` inside grok makes the new session the one to resume. If grok exits before its session starts, the agent reads DONE and keeps its session.
- **Clone.** `mngr create <name> grok --from <agent>` copies the source agent's current session into the new agent.
- **Adopt.** `--adopt <session id or session directory>` copies a session from `~/.grok/agent-host/sessions`, a live local grok agent, or a preserved one.
- **A copied session**:
  - keeps the source's session id, and the agent resumes it;
  - opens in the agent's work dir, which mngr writes into the copy, and grok tells the model that the workspace folder changed;
  - comes without the sessions of its subagents;
  - keeps its source's role, which grok fixes when it creates a session; the agent's own role applies to the sessions it starts later;
  - leaves its earlier conversation in the source's transcript: the new agent's transcript starts with its own first prompt.
- **Preserve.** With `preserve_on_destroy = true`, `mngr destroy` first copies to `<local_host_dir>/preserved/`, where `--adopt <session id>` finds them: the agent's transcripts, grok's session store (`agent-host/sessions`), grok's per-work-dir files, which hold its own transcripts (`agent-host/projects`), and the memory store when `memory = true`.

### Claude Code isolation

With `isolate_from_claude_config = true` (the default), grok imports none of your Claude Code or Cursor configuration: hooks, plugins, skills, rules, agents, MCP servers and sessions (and none of your Codex sessions).

- Agent definitions in `~/.claude/agents/*.md` and `~/.grok/agents/*.md` are turned off by name; one added later stays selectable until `mngr create <name> --reuse --update`.
- Still loaded: `AGENTS.md` and `CLAUDE.md` in the work tree once the folder is trusted, and `~/.agents/skills`.
- **Still applied:** your Claude Code `permissions.deny` rules in `~/.claude/settings.json` deny tools inside a grok agent, and can block a tool the agent needs.

With `isolate_from_claude_config = false`:

- grok keeps the Claude Code and Cursor skills, rules, agents and MCP servers that are not part of a Claude Code plugin, the Claude Code, Cursor and Codex sessions, and the agent definitions in `~/.grok/agents`;
- every Claude Code and Cursor hook stays off;
- each plugin in your Claude `enabledPlugins` is disabled by name, which also drops its skills and agents;
- the `env` block of your Claude settings reaches grok's tool processes.

### Folder trust

Grok asks before trusting a folder that holds project configuration (`AGENTS.md`, `CLAUDE.md`, `.mcp.json`, `.envrc`, and so on); trust lets it load the folder's MCP servers, LSP config, `.envrc`, project hooks and plugins. mngr records the trust before launch, for the key grok uses: the repository root (the main checkout for a linked worktree), otherwise the work dir, with symlinks resolved. It does so only with consent:

1. Your own `${GROK_HOME:-~/.grok}/trusted_folders.toml` already trusts the key: mngr copies the grant.
2. `auto_dismiss_dialogs_at_startup = true` or `mngr create --yes`: mngr trusts it.
3. An interactive terminal: mngr asks, defaulting to no; declining aborts the create.
4. Otherwise the create fails, naming `--yes` and `auto_dismiss_dialogs_at_startup`.

- A new grant is also written to your own `trusted_folders.toml`, so later agents for that folder, and your own `grok` runs there, do not ask again.
- A work dir that is `$HOME` or `/` gets grok's provisional trust, and nothing is recorded.
- mngr never turns grok's folder trust off.

### Settings mngr turns off

In every agent's `config.toml` mngr turns off the following; `settings_overrides` can turn each back on, with its table merged, such as `[settings_overrides.features] remote_control = true` with `"features" = "extend"` in `__mngr_merge`:

- codebase upload and workspace teleport (`[harness]`);
- Remote Control and cloud agents (`[features] remote_control`, `cloud_agents`), so `/remote` and `grok cloud send` refuse in an agent;
- the daemon grok windows can share (`[features] shared_daemon`);
- the model's tool for drafting feedback to xAI on grok's daemon route (`[features] send_feedback_tool = false`); `/feedback` still works;
- tips, prompt suggestions and the changelog fetch;
- the spinner in the terminal title, which tmux shows in its status line and the terminal tab: when `settings_overrides` leaves `[ui.notifications.title] items` unset, mngr writes grok's default items without `spinner`, `["action-required", "activity", "session-name", "grok"]`;
- the question about running subagents when a turn is cancelled (`[ui] cancel_subagents_on_turn_cancel = "always_stop"`): Ctrl+C stops them with the turn;
- quitting on one Ctrl+C (`[ui] single_ctrl_c_quit = false`), keeping grok's two-press quit: a stray Ctrl+C after a turn ends only arms quit;
- combining queued messages into one turn (`[ui] combine_queued_prompts = false`);
- a preselected always-allow row on permission cards (`[ui] default_selected_permission = "allow_once"`), so Enter on a card allows the call once;
- the fetch of xAI's remote settings, for an agent whose `settings_overrides` defines a model with its own credential (`base_url`, `api_key` or `env_key` in a `[model.<id>]` table);
- cross-session memory, unless `memory = true`. mngr writes that value to `[memory] enabled` and to `[memory_v2] enabled`, which grok reads first, so no server default decides. With it on, grok keeps its memory store in the agent's grok home; clones and adoptions start without it.

mngr requires the following; `mngr create` fails when `settings_overrides` changes or drops one, or `cli_args` or the arguments after `--` pass `--minimal` or a `--sandbox` other than `off`:

- multiline input off (`[ui] multiline_default = false`), so Enter sends;
- compact mode off (`[ui] compact_mode = false`), whose footer hides what mngr reads to tell a running turn and typed text;
- vim keys off (`[keys] vim = "off"`), which can garble the text mngr types;
- the full screen (`[ui] screen_mode = "fullscreen"`): minimal mode draws no composer box or footer for mngr to read;
- queued follow-ups (`[ui] follow_up_behavior = "queue"`): a message sent during a turn waits and runs as its own turn;
- no worktrees for `/new` (`[hints] new_session_worktree_mode = "never"`), so a new session opens in the agent's work dir;
- grok's sandbox off (`[sandbox] profile = "off"`), which limits where mngr's hooks can write.

mngr removes from grok's environment at launch each `GROK_*` variable that would override one of these settings, such as `GROK_REMOTE_CONTROL` and `GROK_SANDBOX`, and `AGENT_CLI_EXIT_ON_COMPLETION`, which makes grok quit after a turn.

Left at grok's defaults and the xAI account's settings: telemetry, trace upload, analytics, `/feedback`, campaigns and the account's retention setting.

mngr also writes `[privacy] privacy_banner_acked` into every agent's `config.toml` (a re-render keeps the time already there), which records grok's privacy banner as acknowledged on your behalf.

> **Note:** the privacy banner's text, which accounts get it, and whether `privacy_banner_acked` keeps it away are unverified: no captured session has shown it.

## Upgrade

`mngr upgrade <name>` gives a grok agent that an older mngr created this mngr's files, restarting it if idle; it resumes its session.

- **Rewritten**: the `commands/` scripts and shared shell libraries, and mngr's hooks file (`hooks/mngr.json`) and hook handler in the agent's grok home. The common-transcript scripts are rewritten only where the agent has them.
- **Kept**: `config.toml`, the launch settings, the role and every other file, including hooks added in `config.toml` or in another file of the `hooks/` directory.
- **Skipped**: an agent whose launch command does not run `commands/grok_launch.sh`, until `mngr create <name> --reuse --update` re-creates it.
- **Ready** once grok's SessionStart hook runs in the restarted agent. Otherwise the upgrade fails at `ready`, and mngr reads the agent's screen once to name the screen grok shows and how to clear it.

### An agent created on Grok Build 1.x

1. Install Grok Build 2.x on the agent's host (see [Install](#install)).
2. Run `mngr upgrade <name>`.
3. Run `mngr start <name>` if the agent was stopped.

- After only one of steps 1 and 2, grok runs but mngr does not track the agent: it reads WAITING through every turn, and with grok 2.x `mngr message` times out and the transcript skips those turns. An agent that step 2 restarted before step 1 keeps running grok 1.x until `mngr start <name> --restart`.
- The agent keeps its conversation: grok 2.x imports its session from the agent's 1.x files under the same session id.
- Its transcript keeps what mngr recorded on 1.x and goes on from the first 2.x prompt.
- Its `config.toml` stays as the older mngr rendered it, without the [settings this mngr turns off](#settings-mngr-turns-off) for 2.x, until `mngr create <name> --reuse --update`.
- A session that only Grok Build 1.x has opened in your own `~/.grok` is not in `~/.grok/agent-host/sessions`, where `--adopt` looks, until you resume it once in your own grok.

## What mngr reads from grok

Paths are relative to the agent's grok home unless they say otherwise.

**Files**

- `agent-host/sessions/<session id>/grok-started-run`, the run marker: the id of the session's run in progress, kept from about the start of a prompt's `UserPromptSubmit` hooks until after its last `Stop` hook. mngr's hooks read it each time one runs, and the transcript streamer once a second.
- `agent-host/sessions/<session id>/meta.json`: a session that has it can be resumed. mngr writes its `workspacePaths` in a [copied session](#sessions).
- `agent-host/sessions/<top-level session id>/usage.json`: the token counts, model and `turnId` of each turn.
- `agent-host/projects/<work dir name>/terminals/<task id>.txt`, a background command's terminal file: the `status` in the front matter between its first two `---` lines, `running` until the command ends, then `succeeded` or `failed`. mngr reads it at a `task_complete` notification.
- `agent-host/projects/<work dir name>/agent-transcripts/<session id>/<session id>.jsonl`, and `<session id>/subagents/<child id>.jsonl` for each subagent: one line per message, with its `role` and the `text` and `tool_use` parts of `message.content`. A message that calls a tool has its line from before the call's `PreToolUse` hooks, holding the `tool_use` parts, and its `text` parts from the tool's end at the earliest; a `tool_use` part keeps its `id`. A `Task` call's line is taken out as its subagent starts and written again as a foreground subagent ends. A prompt is in its user line's `<user_query>` block; a subagent's file ends with a `turn_ended` line.
- `config.toml`, at a re-render: the `[models]` choice grok saved after `/model` or `/effort`, and `[privacy] privacy_banner_acked`.
- Outside the agent: `trusted_folders.toml` in your own grok home and, under `share_auth`, the `[consent.answers]` of the `config.toml` beside your credential.

**Hooks.** mngr registers `hooks/mngr.json` for `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `PermissionDenied`, `Stop`, `StopFailure`, `StopCancelled`, `Notification`, `PreCompact`, `PostCompact`, `SubagentStart` and `SessionEnd`. It reads these payload fields: `hookEventName`, `sessionId`, `promptId`, `prompt`, `source`, `reason`, `backgroundTasks` (`id`, `type`, `status`), `error`, `errorDetails`, `notificationType`, `subagentId`, `subagentType`, `toolUseId`, `toolName`, `toolInput`, `toolResult` (for a call that started a background command, its `type` `BackgroundTaskStarted`, `task_id`, `task_type` and `status`), `toolResultTruncated` and `durationMs`. Grok writes the line of a message that calls a tool into its transcript before it runs that call's `PreToolUse` hooks, and with none registered it writes no line until the tool ends. mngr's `PreToolUse` hook records only the start of a `spawn_subagent` call, the hooks' name for `Task`, with its `toolUseId` and `toolInput`.

**Status line.** `model.id`, `effort.level` and `session_name` of the payload grok gives the `[ui.status_line]` command.

**Environment variables grok sets**

- `CURSOR_AGENT`, for every command a grok tool runs. A hook that carries it belongs to a grok one of the agent's tools started, and mngr leaves it out of the agent's records.
- `GROK_AGENT`, for the commands of grok's tools. Under `GROK_AGENT=1` mngr's status-line command writes nothing, and mngr run from such a command takes `~/.grok`, not the inherited `GROK_HOME` or `GROK_AUTH_PATH`, for your own grok.
- `GROK_HOOK_EVENT`: the hook's event, read when the payload names none.

**Command line.** `grok --version`, and the launch flags `--session-id <id>`, `--resume <id>`, `-m`, `--reasoning-effort` and `--rules`.

**Process name.** `grok`, or on Linux a name starting `agent-host-`, the file a grok that re-executed itself runs from.

**Screen** (the agent's tmux pane)

- The composer box: its prompt row `│ ❯` and bottom border `╰─…─╯`.
- The footer under it: key hints joined by `│`, then the channel tag `[unified]`. mngr reads `Enter:send` and `Enter:queue` (the composer holds text), a hint ending `:cancel` (a turn runs, or a permission card is up), a hint holding `again to` (one more press quits), and `N/M:select` or `Tab:permission` (a permission card).
- Spinner rows such as `⠴ Responding… 2.9s`, and `Starting session…` or `Resuming session…` during a launch.
- The queue: `▾ Queued N` and the rows `#N <first line> (+N lines)` under it.
- A permission card's selected always-approve option: `(●) … (always-approve mode)`.
- The chip for pasted text: `[Pasted: N lines]`.
- The screens grok shows in place of a session:
  - the trust dialog (`Do you trust the contents of this directory?`);
  - login: the footer `esc  continue signed out … quit` while grok waits for a sign-in in the browser, and a `Sign in with …` row once a sign-in failed;
  - the consent notice (`Quit  q`) and the paywall (`Tier: … [Refresh]`, `Logout  ctrl+l`), read as Grok Build 1.0.62 drew them: Grok Build 2.x has shown neither, without an account or with the one account tried.

  All but the wait for a sign-in end in the version badge `Grok Build  X.Y.Z`.

## For programs on the agent's host

`agent_state_dir` is the agent's state dir (`$MNGR_AGENT_STATE_DIR`) as a local path.

- `grok_config.get_grok_home(agent_state_dir)` returns the agent's `GROK_HOME`.
- `grok_sessions.list_local_root_session_dirs(agent_state_dir)` returns the [session directory](#sessions) of each top-level session that has one, in the order the agent first opened them.
- `grok_sessions.find_local_session_dir(agent_state_dir, session_id)` returns that directory for any session, such as a subagent's child session, or `None`.
- `grok_config.PROCESS_STARTED_MARKER_FILENAME` is `grok_process_started`, a file in the state dir that the launch script touches each time it starts grok.
- `grok_config.CREDENTIAL_RELATIVE_PATH` is `plugin/grok/credential` in the state dir: written each time the launch script starts grok: `login` when grok's credential file then holds a sign-in, which grok uses over `XAI_API_KEY`, else `api_key`.
- `resources.grok_hook.SESSION_STARTED_FILENAME` is `grok_session_started`, a file in the state dir touched at every top-level session start and removed at launch.
- `resources.grok_statusline.MODEL_STATE_FILENAME` is `model_state.json` in the state dir (see [Model state](#model-state)).
- `resources.grok_statusline.SESSION_TITLE_RELATIVE_PATH` is `status/session_title` in the state dir (see [Session title](#session-title)).
- `grok_config.write_pinned_grok_home_config(grok_home)` lays the settings mngr pins in an agent's `config.toml` over a grok home's own, for a grok run outside an agent such as a sign-in: approval prompts on, memory off, no status-line command or title items. Every other key is kept with the file's comments and layout, `[consent.answers.*]` included, so an agent whose `GROK_AUTH_PATH` is that home's `auth.json` takes those answers at its next provision.
- `grok_config.build_pinned_grok_environment(grok_home=..., is_isolated_from_claude_config=True)` returns the environment variables to run that grok with.

A session directory holds grok's own files for the session, such as `meta.json` and `grok-started-run`, and not its [transcript](#what-mngr-reads-from-grok). Whether a turn runs, the background tasks and how the last turn ended come from `mngr list` (`state`, `background_tasks`, `turn_end`), not from these files.

## Troubleshooting

- **"mngr needs Grok Build 2.x"**: see [Install](#install).
- **An error that names a screen** (login, folder trust, consent notice, permission card) says how to clear it. A trust dialog or consent notice of an agent that exists can also be answered through `mngr connect <agent>`.
- **"the account has no subscription that includes Grok Build"** (the paywall): sign in with a qualifying account, or use `XAI_API_KEY` with `share_auth = false`. Do not press keys on this screen: `l` logs out and deletes the credential file, which under `share_auth` is your own.
- **"grok's last turn hit a rate limit ... and grok shows no composer"**: the last turn failed with `rate_limit` and grok shows no composer, as on its usage-limit card. Answer what grok shows through `mngr connect <agent>`.
- **"grok's SessionStart hook did not run"**: grok did not reach its session view, and mngr recognised no [screen](#what-mngr-reads-from-grok); the agent's pane is in mngr's log.
- **A hook failure line in grok's TUI** (`◆ <event> hook (global/mngr) failed, ignored: …`): mngr's hook handler could not run, so the agent's state is unreliable. Check that `python3` 3.9 or newer is on the host's `PATH`, then run `mngr upgrade <name>` to reinstall the handler.
- **`model_state.json` does not follow `/model` or `/effort`**: a `[status line: …]` row in grok means mngr's status-line command could not run; check `python3` as above, then run `mngr upgrade <name>`. An agent whose `config.toml` an older mngr rendered without the command writes no `model_state.json` until `mngr create <name> --reuse --update`.
- **No `session_title` in `mngr list`**: an agent whose status-line command an older mngr installed writes no `status/session_title` until `mngr upgrade <name>`; otherwise check as for `model_state.json` above.

Logs, under `$MNGR_AGENT_STATE_DIR`:

- `logs/grok_hooks.log`: one line per run of mngr's handler, `<time> event=<event> session=<id> prompt=<id> <outcome>`. An error inside the handler reads `error:<exception>` and shows nowhere else, as grok sees that run succeed; a handler that could not run writes no line.
- `logs/grok_statusline.log`: `<time> error:<exception>` for a status-line run that could not read its payload or write `model_state.json` or `status/session_title`.
- `events/logs/grok_launch/events.jsonl`: the launch script's log.

See the [mngr agent types documentation](https://github.com/imbue-ai/mngr/blob/main/libs/mngr/docs/concepts/agent_types.md) for more details.
