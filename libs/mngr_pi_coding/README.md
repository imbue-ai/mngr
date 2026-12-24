# mngr-pi-coding

Plugin that registers the `pi-coding` agent type for mngr.

[Pi](https://github.com/earendil-works/pi/tree/main/packages/coding-agent) is a minimal terminal coding harness (published on npm as `@earendil-works/pi-coding-agent`). This plugin runs it as a fully-featured mngr agent: lifecycle-aware (RUNNING vs WAITING), transcript-capturing, and resumable across restarts.

## Usage

```bash
mngr create my-agent pi-coding
```

Pass arguments to the pi command with `--` (e.g. to pick a provider/model):

```bash
mngr create my-agent pi-coding -- --provider anthropic --model claude-haiku-4-5
```

Pi needs a provider credential. The simplest path is to set an API key in your
environment and pass it through, e.g. `mngr create my-agent pi-coding --pass-env ANTHROPIC_API_KEY`,
or run `pi` once and use `/login` to populate `~/.pi/agent/auth.json` (which the
plugin shares into each agent).

> **Tool permissions.** pi runs tools -- including shell commands -- without a confirmation
> gate: it has no built-in approval prompts, and mngr adds none. To restrict an agent, use
> pi's own `--tools <allowlist>` via `cli_args`, or run untrusted work in a sandbox.

## What you get

- **Per-agent isolation.** Each agent gets its own pi config dir, so settings,
  sessions, and state never collide. Your `~/.pi/agent/` auth and settings are
  shared in, so a `/login` or token refresh in any agent propagates to the rest.
  Agents hide pi's streamed thinking text by default (`hide_thinking_block`): when
  your settings leave `hideThinkingBlock` unset, each agent gets its own copy of
  them with the key added, instead of a link to `~/.pi/agent/settings.json`.
- **RUNNING vs WAITING.** `mngr list` shows whether the agent is mid-turn or idle.
- **Transcripts.** `mngr transcript my-agent` renders the conversation.
- **Session title.** The session name set with pi's `--name` flag or `/name` command is the agent's
  session title in `mngr list`, kept while the agent is stopped or on an unnamed session. pi generates
  no name, so an agent that never named a session has no session title. On pi older than 0.80.3 a
  `/name` reaches the session title when the agent restarts. A name passed at create time
  (`-- --name ...`) is applied again on every restart, replacing a later `/name`.
- **Resume.** `mngr stop` then `mngr start` continues the same pi session with full
  context.
- **Upgrade.** `mngr upgrade my-agent` gives an agent that an older mngr created this mngr's
  lifecycle extension (`commands/mngr_pi_lifecycle.ts`), restarting it if idle; it resumes the
  same pi session. Every other file stays as it is.
  - An agent whose launch command does not load the extension is skipped until
    `mngr create my-agent --reuse --update` re-creates it. One that does not resume its pi
    session is skipped until you turn `resume_session` on (or drop `--no-session`) and
    re-create it the same way.
  - The upgrade is `ready` once the restarted extension writes its readiness sentinel;
    otherwise it fails at `ready`.
  - pi reports no dialog and no work between turns, so the restart ends a running `!`
    command or a process the agent started.

## Configuration

Define a custom variant in your mngr config (`mngr config edit`):

```toml
[agent_types.my_pi]
parent_type = "pi-coding"
cli_args = "--provider anthropic --model claude-haiku-4-5"
```

Then create agents with your custom type:

```bash
mngr create my-agent my_pi
```

Tunables on the `pi-coding` agent type:

<!-- BEGIN GENERATED CONFIG TABLE (scripts/make_cli_docs.py) -->
| Setting | Default | Description |
|---|---|---|
| `command` | `pi` | Command to run the pi coding agent. |
| `sync_home_settings` | `true` | Share settings.json and resource dirs from ~/.pi/agent/ into the per-agent config dir. |
| `hide_thinking_block` | `true` | Set pi's `hideThinkingBlock` in the per-agent settings when the user's settings leave it unset, so the tmux pane shows a `Thinking...` placeholder instead of spending CPU rendering streamed thinking text that nobody is watching. An explicit `hideThinkingBlock` in ~/.pi/agent/settings.json wins. When the key is added to a synced settings.json, the agent gets its own copy instead of a symlink, so later edits to the home file, or settings changed inside the agent, do not cross over. On a local host, re-creating the agent (`--reuse --update`) keeps that copy. |
| `share_home_npm_dir` | `false` | Symlink the per-agent pi npm dir to the shared ~/.pi/agent/npm instead of copying it (local hosts only). The default copy gives every agent a UNIQUE npm path, which is a cache miss for pi's jiti transpile cache (keyed by absolute path) -- so a fresh agent re-transpiles all extension TypeScript from scratch (~16-24s for a couple of extensions). Sharing the one stable path lets that cache hit across agents, cutting extension-heavy startup from ~30s to ~10s. SAFE ONLY when every package pinned in settings.json is already installed in ~/.pi/agent/npm (e.g. baked into the image): if pi has to install a missing package it writes into node_modules, and a shared dir would race across concurrent agent startups and mutate the user's home npm. The copy default exists precisely to avoid that race, so leave this off unless the extension set is fully pre-seeded. Ignored on remote hosts, which have no shared home npm. |
| `sync_auth` | `true` | Share ~/.pi/agent/auth.json into the per-agent config dir. |
| `check_installation` | `true` | Verify pi is installed (and install on remote hosts when allowed). If False, assumes it is already present. |
| `version` | unset | Pin the pi CLI version to install (e.g., '1.2.3'). When set, installation runs `npm install -g @earendil-works/pi-coding-agent@<version>` and provisioning verifies the installed pi matches (see `version_mismatch`), whether or not `check_installation` is set. When None (the default), installs the latest version. |
| `version_mismatch` | `ERROR` | What provisioning does when the installed pi does not report the pinned `version`. `ERROR` (default): fail the create. `WARN`: log a warning and continue on the installed binary. |
| `update_policy` | unset | How to handle pi's startup version check. NEVER sets PI_SKIP_VERSION_CHECK=1 in the agent environment so pi does not phone home to compare against the latest release; AUTO leaves the check enabled. ASK has no interactive flow for pi and behaves like AUTO. When unset (the default), resolves to NEVER (check disabled) -- set AUTO to leave pi's startup version check enabled. (pi only notifies about updates -- it never self-replaces -- so this governs the startup check, not a background update.) |
| `auto_allow_permissions` | `true` | pi runs every tool without an approval prompt, so it always operates unattended; setting this to False is an error because pi cannot enforce a deny. |
| `resume_session` | `true` | Resume this agent's pi session on start, so stop/start keeps context. Safe on first start (pi starts fresh when there is no recorded session yet). |
| `emit_common_transcript` | `true` | Emit the transcript `mngr transcript` reads. The raw pi transcript is always captured; this gates only the common-envelope conversion. |
| `emit_raw_transcript` | `true` | Capture the raw pi message stream. |
| `auto_dismiss_dialogs_at_startup` | `false` | Trust the workspace without prompting, suppressing pi's 'Trust project folder?' dialog. When set, mngr launches pi with `--approve` so pi auto-trusts the project folder for the run. Also implied by `mngr create --yes`. When False and the source repo is not already trusted, mngr prompts interactively and refuses to run non-interactively. |
| `preserve_on_destroy` | `true` | When destroying this agent, first copy its transcripts and resumable session store to <local_host_dir>/preserved/ so they survive. Set to False to discard them. |
| `output_style` | `None` | Name of an output style (from .agents/output-styles/) whose body is written verbatim to APPEND_SYSTEM.md in the per-agent pi config dir, so pi appends it to its system prompt every turn. pi has no native output-style setting, so the style reaches it as appended instructions -- the pi analogue of codex's developer_instructions. |
| `append_system_prompt` | `()` | Extra system-prompt blocks appended (before the output-style body) to APPEND_SYSTEM.md. Write `append_system_prompt__extend = [...]` in a template so stacked roles each contribute a block. |
<!-- END GENERATED CONFIG TABLE -->

See the [mngr agent types documentation](https://github.com/imbue-ai/mngr/blob/main/libs/mngr/docs/concepts/agent_types.md) for more details.
