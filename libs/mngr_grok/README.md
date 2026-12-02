# imbue-mngr-grok

The `grok` agent-type plugin for [`mngr`](https://pypi.org/project/imbue-mngr/): runs xAI's
[Grok Build](https://github.com/xai-org/grok-build) CLI (`grok`) as an mngr agent that mngr can
monitor (RUNNING/WAITING), message, transcript, stop and resume, clone, adopt and isolate per agent.

This plugin runs Grok Build's own agent, with its tools and subagents. To use Grok models in
another harness, use the `opencode` or `pi-coding` agent type with your xAI credential instead.

## Installation

```bash
uv tool install imbue-mngr --with imbue-mngr-grok
# or, on an existing install:
mngr plugin add imbue-mngr-grok
```

Install Grok Build from npm (Node 20 or newer):

```bash
npm install -g @xai-official/grok
grok --version    # grok 1.0.62 (<build hash>)
```

- The plugin is tested with Grok Build 1.0.62. Nothing is pinned by default; set `version = "1.0.62"` to install and enforce that version.
- Do not install the community `grok-cli` (`superagent-ai/grok-cli`): it is a different program that installs a binary also named `grok`, and this plugin does not work with it. Provisioning fails when `grok --version` prints something other than Grok Build's `grok X.Y.Z (<build hash>)`.
- When `grok` is missing, provisioning installs it with `env -u GROK_HOME npm install -g @xai-official/grok` (with `@<version>` when `version` is set) and fails unless the installed `grok --version` runs: on a local host after you confirm or with `mngr create --yes`, and on a remote host when `is_remote_agent_installation_allowed` is true (the default).
- The agent's host also needs `python3` 3.9 or newer (for mngr's hook handler, status line and transcript scripts) and git 2.13 or newer.

## Signing in

- **Shared login (default, `share_auth = true`).** Each agent's `GROK_AUTH_PATH` points at your credential file (`$GROK_AUTH_PATH`, else `${GROK_HOME:-~/.grok}/auth.json`), so one `grok login` signs in every agent on that host and token refreshes are shared. A `GROK_AUTH_PATH` set in the agent's environment wins.
- **API key.** Pass `XAI_API_KEY` to the agent: `mngr create my-agent grok --pass-env XAI_API_KEY`. A stored login takes precedence over the key, so set `share_auth = false` to use the key while you are logged in.
- **API key only (`share_auth = false`).** No stored login reaches the agent: neither your credential file nor a `GROK_AUTH_PATH` in its environment. The agent needs `XAI_API_KEY`; without it, grok starts on its login screen and the create fails.
- **Remote hosts.** The shared credential is the remote user's `~/.grok/auth.json`, not your local one. Run `grok login --device-auth` on the remote host once, or pass `XAI_API_KEY`.

A login needs an xAI subscription that includes Grok Build; an account without one gets a paywall screen. API keys are not subject to the paywall.

## Usage

```bash
mngr create my-agent grok
mngr message my-agent -m "Summarize the open TODOs in src/"
mngr transcript my-agent
```

Arguments after `--` are passed to `grok`.

## Configuration

Define a custom variant in your mngr config (`mngr config edit`):

```toml
[agent_types.grok_reviewer]
parent_type = "grok"
model = "grok-4.6"

[agent_types.grok_reviewer.settings_overrides.permission]
allow = ["Bash(git *)", "Read(src/**)"]
deny = ["Bash(rm *)"]
```

`settings_overrides` is a patch onto the `config.toml` mngr renders for the agent. A bare key assigns, and mngr refuses an assignment that would drop a table it writes; declare a merge in `__mngr_merge` instead (mngr's config README has the details):

```toml
[agent_types.grok_reviewer.settings_overrides.ui]
prompt_suggestions = true
[agent_types.grok_reviewer.settings_overrides.__mngr_merge]
"ui" = "extend"   # keeps the permission_mode mngr writes
```

Configuration is rendered when the agent is created; `mngr create <name> --reuse --update` renders it again, and `mngr upgrade` leaves it as it is (see [Upgrade](#upgrade)).

### Fields

- `command` (default `"grok"`): the command that runs Grok Build; it may carry a launcher prefix. `cli_args` and the arguments after `--` follow it.
- `model` (default unset): launches grok with `-m <model>`. Unset keeps the account's default, or the model chosen inside the agent with `/model`.
- `reasoning_effort` (default unset): launches grok with `--reasoning-effort <value>`. Unset keeps grok's default, or the effort chosen inside the agent.
- `append_system_prompt` (default `[]`) and `output_style` (default unset): the agent's role, joined in that order and passed with `--rules`. `output_style` names a file in the work dir's `.agents/output-styles/` by its `name:` frontmatter. The role is limited to 100,000 bytes.
- `auto_allow_permissions` (default `false`): when true, grok approves every tool call (`[ui] permission_mode = "always-approve"`), and deny rules still apply. When false, the mode is written as `"ask"`.
- `auto_dismiss_dialogs_at_startup` (default `false`): trust the work dir for grok without asking (see [Folder trust](#folder-trust)).
- `settings_overrides` (default `{}`): folded last onto the agent's `config.toml`; layers from several config scopes accumulate. Its `[permission]` table (`allow`, `ask`, `deny`) is the agent's permission policy.
- `share_auth` (default `true`): see [Signing in](#signing-in).
- `isolate_from_claude_config` (default `true`): see [Claude Code isolation](#claude-code-isolation).
- `memory` (default `false`): see [Privacy and memory](#privacy-and-memory).
- `check_installation` (default `true`): install grok when it is missing and check that `grok --version` reports Grok Build; false assumes it is present.
- `version` (default unset): the grok version to install; provisioning checks it against `grok --version`, per `version_mismatch`.
- `version_mismatch` (default `ERROR`): what provisioning does when the installed grok does not report the pinned `version`: `ERROR` fails the create, `WARN` logs a warning and continues on the installed grok.
- `update_policy` (default unset, which means `NEVER`): `NEVER` sets `GROK_DISABLE_AUTOUPDATER=1` (unless the agent's environment sets it) and `[cli] auto_update = false`, so the installed build stays put. `AUTO` leaves grok's updater on; `ASK` behaves like `AUTO`.
- `emit_common_transcript` (default `true`): emit the transcript `mngr transcript` reads.
- `preserve_on_destroy` (default `true`): see [Sessions](#sessions).

## How a grok agent behaves

Each agent runs with its own `GROK_HOME` under `$MNGR_AGENT_STATE_DIR/plugin/grok/home`. Your own `~/.grok` configuration (MCP servers, skills, rules, hooks) is not carried in. What does carry over is your folder-trust grant for the work dir and, under `share_auth`, your credential and the xAI notices you accepted.

### Lifecycle

mngr's hooks, in the agent's grok home, mark the agent RUNNING from a prompt's submission until grok records that turn's `turn_completed` in its session log, and while a subagent runs that no end-of-turn `Stop` has listed as background work. The turn ends there rather than at grok's `Stop` hook, because a blocking `Stop` hook keeps the turn going; the transcripts are flushed before the agent reports WAITING or RUNNING_BACKGROUND.

- A turn that ends with a background subagent or background shell still running leaves the agent RUNNING_BACKGROUND rather than WAITING: the turn's `Stop` records each task grok lists in flight, which `mngr list` shows as `background_tasks`, each with its `kind` (`SHELL` for a shell, `SUBAGENT` for a subagent), grok's own task type as its `native_type`, and the time of that `Stop` as its `last_seen_at`. A background task stays listed until a later end-of-turn `Stop` no longer lists it in flight, its subagent ends, or a top-level grok session starts or ends; it never expires by age. While one was last seen within the past day -- or within `HOOK_BACKGROUND_TASK_KEEPALIVE_SECONDS`, for an agent whose environment sets that -- the agent counts as active, which keeps its host from idling out; the setting affects nothing else. Once that turn has ended, a permission card such a subagent shows leaves the agent RUNNING_BACKGROUND.
- A background subagent that finishes keeps the agent RUNNING through grok's follow-up turn for it.
- A background shell that finishes leaves the agent RUNNING_BACKGROUND until grok's follow-up turn for it makes the agent RUNNING.
- A turn cancelled with Ctrl+C ends at grok's `StopCancelled` hook, which can come before the transcripts are flushed. A turn grok ends without reporting it (such as one cancelled with Ctrl+C before its first reply, whose prompt grok puts back in the input box) ends at grok's idle notification, about a minute later, or, when mngr pressed that Ctrl+C while only one top-level session had a turn running, as soon as mngr has cleared what grok put back (5 seconds after the press when grok first shows the input box empty).
- `mngr list` shows how the last top-level turn ended as `turn_end`: `COMPLETED` (native type `end_turn`) when grok records the turn's `turn_completed{end_turn}`, `FAILED` with the `StopFailure` hook's `error`, or `INTERRUPTED` with the `StopCancelled` hook's `reason` (`user_interrupt` for a Ctrl+C). The next top-level prompt removes it, so it is null while a turn runs, and it stays null after a turn grok ends without reporting it.
- `mngr list` shows `waiting_reason`: `PERMISSIONS` while a permission card is open during a turn, `END_OF_TURN` otherwise. The batched listings of the Modal and VPS providers show an agent waiting on a permission card as RUNNING.

### Messages and keys

- A message sent while grok is busy is queued by grok and runs after the current turn, also while that turn waits on a foreground subagent or on a background task's output, which grok lets finish. `mngr message` succeeds once the queued row or the prompt's submission names that message.
- A slash command is confirmed the same way or, for one that starts a session such as `/new`, once that session starts, and a `/model` (or `/m`) or `/effort` once it changes `model_state.json` (see [Model state](#model-state)). One that leaves none of this evidence, such as a `/model` naming the model already in use, is reported sent after a short wait, with a warning. Sent during a turn, `/compact` is queued and compacts once the turn ends, and `/model` switches the model at once, for the rest of that turn too.
- A message starting with `!` runs as a shell command in grok's shell mode, which fires no hook, so like a slash command that leaves no evidence it is reported sent after a short wait, with a warning.
- mngr presses Enter again only while grok's footer shows the text still in the composer.
- mngr never types into a screen other than the session composer: the login, folder-trust, consent and paywall screens, or a permission card. Keys act on those screens, so `mngr create` and `mngr message` fail with an error naming the screen instead (see [Troubleshooting](#troubleshooting)). A create that fails this way removes a new agent and keeps one it updates (`--reuse --update`).
- mngr refuses to press Ctrl+O (saves always-approve), Shift+Tab (cycles the permission mode, which can save always-approve), Ctrl+Q (quits grok; `mngr stop` stops the agent), or `1` on a permission card or Enter while its always-approve option is selected (always-approve for every tool).
- mngr presses grok's send now like any other key: Enter on an empty composer under a queued message ends the running turn, also one waiting on a background task's output, and runs the queued message at once, while background commands keep running. Grok records the cut turn as `cancelled` without a `StopCancelled` hook, so the agent reads RUNNING straight through to the queued message's turn, whose end `turn_end` then shows.
- mngr presses Ctrl+C only to cancel a running top-level turn: a turn is in flight (a background subagent or the follow-up turn grok is about to start for one does not count), a fresh look at the pane shows its `Ctrl+c:cancel` hint, and the composer is empty. Otherwise it refuses, because on an idle grok Ctrl+C arms quit (a second press quits) and with text in the composer it only clears the text. Ctrl+C presses are at least 1.5 seconds apart, and the conditions are checked after that wait. When only one top-level session has a turn running, mngr then waits up to 5 seconds for grok to end it. A turn grok drops instead (one cancelled before its first reply) mngr ends itself: at once after clearing what grok put back in the input box, the prompt or its `[Pasted: N lines]` chip, with one more Ctrl+C, or at the 5-second mark when grok first shows the input box empty, leaving anything typed into it meanwhile. When that clear or mngr's end of the turn does not take, the press fails and mngr leaves the turn recorded (the agent reads RUNNING). A turn grok still runs 5 seconds after the press is left for grok to end. When turns run in more than one top-level session, mngr cannot tell which one the Ctrl+C reached, so the press returns at once and a turn grok drops ends at grok's idle notification.

### Model state

mngr registers its own status-line command in the agent's `config.toml` (`[ui.status_line]`). It prints nothing, so grok shows no status row, and writes `$MNGR_AGENT_STATE_DIR/model_state.json`, `{"model": "<model id>", "effort": "<effort level>" | null, "fast": false}`, when grok's session starts and within about a second of a `/model` or `/effort` switch, and only when that content changes. The model id is the API id grok reports (`grok-4.6`, or a custom model's `model`). A `settings_overrides` that sets its own `[ui.status_line]` replaces mngr's command and stops the file being written; one that leaves out `type` or `command` needs `"ui.status_line" = "assign"` in `__mngr_merge`. An agent whose `config.toml` an older mngr rendered without the command writes no `model_state.json` until `mngr create <name> --reuse --update`.

### Claude Code isolation

With `isolate_from_claude_config = true` (the default), grok imports none of your Claude Code or Cursor configuration: hooks, plugins, skills, rules, agents, MCP servers and sessions (and none of your Codex sessions). Agent definitions in `~/.claude/agents/*.md` and `~/.grok/agents/*.md` are turned off by name; one added later stays selectable until `mngr create <name> --reuse --update`.

- Still loaded: `AGENTS.md` and `CLAUDE.md` in the work tree once the folder is trusted, and `~/.agents/skills`.
- **Still applied:** your Claude Code `permissions.deny` rules in `~/.claude/settings.json` still deny tools inside a grok agent, and can block a tool the agent needs.

With `isolate_from_claude_config = false`, grok keeps the Claude Code and Cursor skills, rules, agents and MCP servers that are not part of a Claude Code plugin, the Claude Code, Cursor and Codex sessions, and the agent definitions in `~/.grok/agents`, while every Claude Code and Cursor hook stays off. Each plugin in your Claude `enabledPlugins` is disabled by name, which also drops its skills and agents, and the `env` block of your Claude settings reaches grok's tool processes.

### Folder trust

Grok asks before trusting a folder that holds project configuration (`AGENTS.md`, `CLAUDE.md`, `.mcp.json`, `.envrc`, and so on); trusting it lets grok load the folder's MCP servers, LSP config, `.envrc`, project hooks and plugins. mngr records the trust before launch, for the key grok uses: the repository root (the main checkout for a linked worktree), otherwise the work dir, with symlinks resolved. It does so only with consent:

1. Your own `${GROK_HOME:-~/.grok}/trusted_folders.toml` already trusts the key: mngr copies the grant.
2. `auto_dismiss_dialogs_at_startup = true` or `mngr create --yes`: mngr trusts it.
3. An interactive terminal: mngr asks, defaulting to no; declining aborts the create.
4. Otherwise the create fails, naming `--yes` and `auto_dismiss_dialogs_at_startup`.

A new grant is also written to your own `trusted_folders.toml`, so later agents for that folder, and your own `grok` runs there, do not ask again. A work dir that is `$HOME` or `/` gets grok's provisional trust, and nothing is recorded. mngr never turns grok's folder trust off.

### Privacy and memory

Grok's telemetry, trace upload, analytics, feedback and campaigns follow grok's defaults and the xAI account's settings, as the other agent types' CLIs follow theirs. mngr turns off grok's codebase upload and workspace teleport (`[harness]`), its leader mode, tips, prompt suggestions and changelog fetch, sets `[ui] cancel_subagents_on_turn_cancel = "always_continue"` so Ctrl+C cancels a turn without asking about running subagents and leaves them running, and an agent whose `settings_overrides` defines a model with its own credential (`base_url`, `api_key` or `env_key` in a `[model.<id>]` table) does not fetch xAI's remote settings.

mngr also writes `[privacy] privacy_banner_acked` into every agent's `config.toml` (a re-render keeps the time already there). That records grok's privacy banner, one of the screens grok can show before the session view, as acknowledged on your behalf. mngr does not change the account's retention setting.

> **Note:** the privacy banner's text, which accounts get it, and whether `privacy_banner_acked` keeps it away are unverified: no captured session has shown it.

`memory = false` (the default) writes `[memory] enabled = false`, so no server default turns grok's cross-session memory on. With `memory = true`, grok keeps its memory store in the agent's grok home; clones and adoptions start without it.

### Sessions

- **Resume.** mngr chooses each agent's session id. `mngr stop` then `mngr start` resumes the agent's latest session; `/new` inside grok makes the new session the one to resume. If grok fails before its session starts (for example, when the session cannot be resumed), the launch starts a fresh session.
- **Clone and adopt.** `mngr create <name> grok --from <agent>` copies the source agent's current session into the new agent, and `--adopt <session id or session directory>` copies one from `~/.grok/sessions`, a live local grok agent, or a preserved one. The first launch forks the copy into the agent's own session. A fork keeps its source session's role, because grok fixes a session's system prompt when the session is created; the agent's own role applies to the sessions it starts later. A clone or adoption fails for a work dir whose URL-encoded path exceeds 255 bytes.
- **Preservation.** With `preserve_on_destroy = true`, `mngr destroy` first copies the agent's transcripts and grok sessions (and its memory store when `memory = true`) to `<local_host_dir>/preserved/`, where `--adopt <session id>` finds them.

### Upgrade

`mngr upgrade <name>` gives a grok agent that an older mngr created this mngr's `commands/` scripts and shared shell libraries, and mngr's hooks file (`hooks/mngr.json`) and hook handler in its grok home, restarting it if idle; it resumes its session. The common-transcript scripts are rewritten only where the agent has them. `config.toml`, the launch settings, the role and every other file stay as they are, including hooks added in `config.toml` or in another file of the `hooks/` directory.

- An agent whose launch command does not run `commands/grok_launch.sh` is skipped until `mngr create <name> --reuse --update` re-creates it.
- The upgrade is `ready` once grok's SessionStart hook runs in the restarted agent; otherwise it fails at `ready`. grok shows its login, consent, folder-trust and paywall screens before its session starts and runs no hook for them, so on that failure mngr reads the agent's screen once to name the screen grok shows and how to clear it.

## For programs on the agent's host

Programs running on a grok agent's host can use these; `agent_state_dir` is the agent's state dir (`$MNGR_AGENT_STATE_DIR`) as a local path:

- `grok_config.get_grok_home(agent_state_dir)`: the agent's `GROK_HOME`.
- `grok_config.PROCESS_STARTED_MARKER_FILENAME`: `grok_process_started` in the state dir, touched each time the launch script starts grok. `resources.grok_hook.SESSION_STARTED_FILENAME`: `grok_session_started`, touched at every top-level session start and removed at launch.
- `resources.grok_statusline.MODEL_STATE_FILENAME`: `model_state.json` in the state dir, the agent's model and effort (see [Model state](#model-state)).
- `grok_sessions.list_local_root_session_dirs(agent_state_dir)`: the directory of each top-level session that has one, named by its session id, in the order the agent first opened them. A session in several buckets resolves to the bucket of the agent's work dir.
- `grok_sessions.find_local_session_dir(agent_state_dir, session_id)`: any session's directory, such as a subagent's child session, or `None`.
- `grok_config.write_pinned_grok_home_config(grok_home)`: lays the settings mngr pins in an agent's `config.toml` over a grok home's own, for grok runs outside an agent such as a sign-in, with approval prompts on, memory off and no status-line command. Every key mngr does not pin is kept with the file's comments and layout, `[consent.answers.*]` included, so an agent whose `GROK_AUTH_PATH` is that home's `auth.json` takes those answers at its next provision. Pair it with `grok_config.build_pinned_grok_environment(grok_home=..., is_isolated_from_claude_config=True)`.

Whether a turn runs, the background tasks and how the last turn ended come from `mngr list` (`state`, `background_tasks`, `turn_end`), not from these files.

## Troubleshooting

- **"grok has no usable credential"** (the login screen): run `grok login` on the agent's host (`grok login --device-auth` on a remote host), or pass `XAI_API_KEY`, then run the failed `mngr create` again, or `mngr create <name> --reuse --update` for an agent that exists. With `share_auth = false` only `XAI_API_KEY` works: pass it when you create the agent (`--pass-env XAI_API_KEY`).
- **"grok is asking whether to trust the agent's work dir"** (the trust dialog): mngr records trust when it creates the agent, so this is a bug; report the work dir's layout. An agent that exists can answer the dialog through `mngr connect <agent>`.
- **"grok shows a notice from xAI"** (a consent notice): run `grok` yourself and accept it, then run the failed `mngr create` again, or `mngr create <name> --reuse --update` for an agent that exists, so the agent copies your answer; with `share_auth = false` nothing is copied. An agent that exists can also accept it through `mngr connect <agent>`.
- **"the account has no subscription that includes Grok Build"** (the paywall): sign in with a qualifying account, or use `XAI_API_KEY` with `share_auth = false`. Do not press keys on this screen: `l` logs out and deletes the credential file, which under `share_auth` is your own.
- **A hook failure line in grok's TUI** (`◆ <event> hook (global/mngr) failed, ignored: …`): mngr's hook handler could not run, so the agent's RUNNING/WAITING state is unreliable. Check that `python3` 3.9 or newer is on the host's `PATH`, then run `mngr upgrade <name>` to reinstall the handler. Failed runs are also recorded in `$MNGR_AGENT_STATE_DIR/events/grok/hook_failures/events.jsonl`, except those of the `Notification` and `SubagentStart` hooks, which grok leaves out of its session log.
- **`$MNGR_AGENT_STATE_DIR/logs/grok_hooks.log`** has one line per run of mngr's handler, `<time> event=<event> session=<id> prompt=<id> <outcome>`. An error inside the handler reads `error:<exception>` and is recorded only here, because grok sees that run succeed; a handler that could not run writes no line. The launch script logs to `$MNGR_AGENT_STATE_DIR/events/logs/grok_launch/events.jsonl`.
- **`model_state.json` does not follow `/model` or `/effort`** (see [Model state](#model-state)): a `[status line: …]` row in grok means mngr's status-line command could not run; check that `python3` 3.9 or newer is on the host's `PATH`, then run `mngr upgrade <name>` to reinstall the command. A run that could not write the file records `<time> error:<exception>` in `$MNGR_AGENT_STATE_DIR/logs/grok_statusline.log`.

See the [mngr agent types documentation](https://github.com/imbue-ai/mngr/blob/main/libs/mngr/docs/concepts/agent_types.md) for more details.
