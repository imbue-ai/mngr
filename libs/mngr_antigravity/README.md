# imbue-mngr-antigravity

Plugin that registers the `antigravity` agent type for mngr.

[Antigravity CLI](https://antigravity.google/docs/cli-overview) is Google's terminal-based AI coding assistant. This plugin runs the CLI (`agy`) as an mngr agent.

## Authentication

Each agent runs `agy` under its own `$HOME` and reads its token from a per-agent path that is, by default, a **symlink to the shared** `~/.gemini/antigravity-cli/antigravity-oauth-token`. Because `agy` writes the token in place, the result is "log in once, anywhere":

- If the shared token already exists, every agent is authenticated with no per-agent login.
- If it doesn't, the first agent you log into writes its token through the symlink to the shared path, authenticating every other agent. Token refreshes propagate the same way.

This works on both Linux and macOS. Set `symlink_oauth_token = false` for full per-agent isolation (each agent authenticates independently).

## Usage

```bash
mngr create my-agent antigravity
```

Pass arguments to the `agy` command with `--`:

```bash
mngr create my-agent antigravity -- --help
```

Each agent gets its own per-agent permissions, model selection, and isolated state (transcripts/conversations), rather than sharing the user's global `~/.gemini`.

For `mngr usage` on antigravity agents, also install `imbue-mngr-antigravity-usage`.

## Configuration

Define a custom variant in your mngr config (`mngr config edit`):

```toml
[agent_types.readonly_agy]
parent_type = "antigravity"
settings_overrides = { permissions = { allow = ["command(git)"], deny = ["command(rm -rf)"], ask = ["command(*)"] }, toolPermission = "proceed-in-sandbox", model = "Gemini 3.8 Flash (Medium)" }
```

To merge onto the base rather than assign, declare the intent in `__mngr_merge` (see the `settings_overrides` field below):

```toml
[agent_types.readonly_agy.settings_overrides.permissions]
allow = ["command(git)"]
[agent_types.readonly_agy.settings_overrides.__mngr_merge]
"permissions.allow" = "extend"   # or "assign"
```

Then create agents with your custom type:

```bash
mngr create my-agent readonly_agy
```

### Fields

- `settings_overrides` (dict, default `{}`) -- a free-form blob merged last into the per-agent `settings.json` (mirrors `mngr_claude`'s field of the same name). A bare key assigns (narrowing-guarded); declare `__mngr_merge` entries (see the example above) to merge or replace instead. The `__extend`/`__assign` suffixes are rejected on this path; mngr's config README documents the full semantics. Common keys:
    - `permissions` -- `{allow, deny, ask}`, each a list of `action(target)` resources. Actions: `read_file`, `write_file`, `read_url`, `execute_url`, `command`, `unsandboxed`, `mcp`. Precedence is **Deny > Ask > Allow**. `command(...)` matches a token-prefix/regex with no path scoping; file/url targets must be **canonical** (on macOS `/tmp` -> `/private/tmp`) -- a wrong target fails open to Ask rather than erroring.
    - `toolPermission` -- the global default mode, e.g. `"proceed-in-sandbox"` or `"request-review"`.
    - `model` -- a display name exactly as listed by `agy models`, e.g. `"Gemini 3.8 Flash (Medium)"`.
- `sync_home_settings` (bool, default `true`) -- base the per-agent `settings.json` on a copy of the user's real `~/.gemini/antigravity-cli/settings.json`, with `settings_overrides` layered on top. When `false`, start from an empty base. This is a data-source choice, not a separate code path. Note that this copies only the **global** `settings.json` scope, which in practice holds theme/telemetry/trust; it does **not** capture the user's model, permission grants, or behavioral policies (`fileAccessPolicy`/`internetPolicy`/etc.), which agy persists in *other* scopes (`config/config.json` `userSettings`, per-project `config/projects/<uuid>.json`) that this copy intentionally does not read -- importing the user's grants would weaken per-agent isolation. Set an agent's model and permission policy explicitly via `settings_overrides`.
- `symlink_oauth_token` (bool, default `true`) -- symlink the shared oauth token into each agent's home (so refreshes propagate) or copy it (`false`) for full isolation.
- `auto_allow_permissions` (bool, default `false`) -- auto-approve every tool call via agy's `--dangerously-skip-permissions` flag. (It is *not* a hook: agy's documented `PreToolUse` `{"decision": "allow"}` output does not gate the `run_command` confirmation dialog -- verified live against agy 1.0.3.) When combined with a `permissions` policy in `settings_overrides`, skip-permissions wins (the policy is moot), matching `mngr_claude`.
- `auto_dismiss_dialogs_at_startup` (bool, default `false`) -- silently trust the source repo without prompting (see Trust below).
- `update_policy` (`AUTO`/`ASK`/`NEVER`, default unset) -- govern agy's background self-updater. `NEVER` sets `AGY_CLI_DISABLE_AUTO_UPDATE=true` in the agent environment so the installed build stays put; `AUTO` leaves the self-updater enabled; `ASK` behaves like `AUTO` (agy has no interactive update flow). Unset resolves to `NEVER` (auto-update disabled) -- set `AUTO` to leave agy's self-updater enabled. Note: agy has **no** version-pinning capability -- Google's installer always installs the latest build (no version argument or env var), so there is no `version` field; use `update_policy = "NEVER"` (the default) to freeze the installed build.
- `emit_common_transcript` (bool, default `true`) -- start a background worker that streams agy's per-conversation JSONL transcripts into `events/antigravity/common_transcript/events.jsonl`. `mngr transcript <agent>` reads from there.

## Conversation resume

`mngr stop` then `mngr start` resumes the agent's prior agy conversation, keeping its full context rather than starting fresh.

## Upgrade

`mngr upgrade <name>` gives an antigravity agent that an older mngr created this mngr's `commands/` scripts and shared shell libraries, and mngr's entries in its agy `settings.json` (the `statusLine`) and `hooks.json` (the `mngr` hook), restarting it if idle; it resumes its conversation. The common-transcript scripts, and the usage writer of `imbue-mngr-antigravity-usage`, are rewritten only where the agent has them. Every other key of `settings.json`, every other hook in `hooks.json`, `GEMINI.md` and every other file stay as they are; `mngr create <name> --reuse --update` re-applies the agent's configuration instead.

- An agent whose launch command does not start mngr's background tasks and run agy under the agent's own home is skipped until `mngr create <name> --reuse --update` re-creates it.
- The upgrade is `ready` once the restarted agy reports a state past initializing and authenticating to mngr's statusLine; otherwise it fails at `ready`, with agy's screen in the log.

## Background tasks

When a turn ends while agy still holds a background task (a command it left running, a timer, a workflow) or a running subagent, the agent reads `RUNNING_BACKGROUND`, and `mngr list` shows one `agy-task-<n>` (kind `SHELL`) per task and one `agy-subagent-<n>` (kind `SUBAGENT`) per running subagent. agy reports how many tasks it holds, not which, so the names are numbers.

While a turn is open or agy holds a background task or a running subagent, mngr's background supervisor refreshes the agent's activity every 15 seconds, so `mngr list` reports its `agent_activity_time` and a host with idle detection on does not stop while the agent works.

## Waiting reason

`mngr list` reports `plugin.antigravity.waiting_reason` for each antigravity agent. While agy holds a tool confirmation dialog open (for example `Run this command?`), the agent reads `WAITING` with reason `PERMISSIONS`. agy reports the open dialog as `tool_confirmation_pending` in the statusLine payload, and mngr's statusLine script raises a `permissions_waiting` marker from it for as long as the dialog is open. Once the turn ends the reason is `END_OF_TURN`; while the turn runs it is empty. With `auto_allow_permissions = true` agy starts with `--dangerously-skip-permissions`, which should keep a confirmation dialog from opening, so the reason should not be `PERMISSIONS`.

## Session title

`mngr list` reports each antigravity agent's `session_title`: the name agy shows for its conversation, which is agy's generated title or the name set with `/rename`. agy reports it as `conversation_title` in the statusLine payload (agy 1.1.27 and later), and mngr's statusLine script writes it to the agent's `status/session_title` whenever it changes. A stopped agent keeps its last session title. It needs `jq` on the agent's host.

## Quota windows

Under a Google sign-in, agy reports the account's quota windows as `quota` in the statusLine payload (as of agy 1.5.21): its 5-hour and weekly windows for Gemini models (`gemini-5h`, `gemini-weekly`) and for third-party models (`3p-5h`, `3p-weekly`). mngr's statusLine script writes them to the agent's `antigravity_quota.json` whenever they change, leaving out the `reset_in_seconds` countdown agy recomputes on every render, and `imbue-mngr-antigravity-usage` shows them in `mngr usage`. It needs `jq` on the agent's host.

## Caveats

- **`agy` PATH shadowing**: if the Antigravity 2.0 desktop app is installed, its bundled `agy` shim can shadow the standalone CLI in `PATH`. Remove the desktop app's `bin/agy` or override `command` with an absolute path to the Go binary.
- **Trust**: agy prompts to trust a folder on first launch. mngr seeds the workspace path into the agent's `settings.json` so it isn't re-prompted. Granting trust is gated: `mngr create --yes` or `auto_dismiss_dialogs_at_startup = true` trust silently; an interactive shell prompts before writing; a non-interactive shell without either opt-in exits cleanly (re-run with `--yes` or set `auto_dismiss_dialogs_at_startup = true`).

See the [mngr agent types documentation](https://github.com/imbue-ai/mngr/blob/main/libs/mngr/docs/concepts/agent_types.md) for more details.
