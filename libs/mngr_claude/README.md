# imbue-mngr-claude

Claude agent type plugin for [mngr](https://github.com/imbue-ai/mngr).

Provides the `claude`, `code-guardian`, and `fixme-fairy` agent types.

## Config dir isolation (`isolate_local_config_dir`)

By default (`isolate_local_config_dir = true`), every Claude agent gets its own
per-agent config directory under `$MNGR_AGENT_STATE_DIR/plugin/claude/anthropic/`
(populated by copying/symlinking from `~/.claude/`), so mngr never has to touch
your default Claude config. Set `isolate_local_config_dir = false` on the agent
type config to have local Claude agents share the user's `$CLAUDE_CONFIG_DIR`
instead:

```toml
[agent_types.claude]
isolate_local_config_dir = false
```

When isolation is disabled (shared mode):

- Only affects local hosts. A non-local agent always uses an isolated config dir
  (the user's config and keychain live on the local machine), so the flag is
  ignored for remote agents rather than rejected.
- `CLAUDE_CONFIG_DIR` resolves to the user's shared dir (`$CLAUDE_CONFIG_DIR`, or
  `~/.claude` when unset) and is injected into the agent environment so claude
  reads the user's real config.
- mngr still writes to the user's Claude config to dismiss the cosmetic startup
  dialogs (trust the work_dir, onboarding, effort callout) so they don't intercept
  automated input -- prompting interactively, or silently when
  `auto_dismiss_dialogs_at_startup` is set -- and, whatever that flag says, to
  switch off the cost threshold and the LSP plugin offer. It writes these into the
  file claude actually reads (`$CLAUDE_CONFIG_DIR/.claude.json`, or
  `~/.claude.json` when unset). It does **not** accept bypass-permissions mode
  there (that is governed by settings.json), and it does no per-agent
  settings.json or keychain provisioning.
  The user is still responsible for logging in (credentials).
- The repo-settings sync fields (`sync_repo_settings`, `override_settings_folder`)
  are silently ignored since shared mode has no per-agent dir to write into.
- Reduced settings support (a scoped, documented limitation of this mode). With
  no per-agent config dir to hold mngr's hooks and `settings_overrides`:
  - mngr writes its hooks **and** the resolved `settings_overrides` patch into
    [its own `--settings` file](#mngrs-own---settings-file), which Claude layers
    (highest precedence) over the user's shared config. The fold's base is only
    mngr's hooks, not the shared config (Claude layers that itself), and an
    override never removes those, so nothing here can narrow.
  - a user-supplied `--settings` (in the command, `cli_args` or `agent_args`) is
    **rejected** at provision: mngr already uses `--settings` here and can't reliably
    merge a second one (its value may be inline JSON, not a file). Put those settings
    in `settings_overrides`, or set `isolate_local_config_dir=True`.

## mngr's own `--settings` file

mngr launches a Claude agent with a `--settings` file it owns,
`$MNGR_AGENT_STATE_DIR/plugin/claude/mngr_managed_settings.json`, and writes that
file afresh on every provision. Claude layers a `--settings` file over your user
settings and the project's `.claude/settings.json` and
`.claude/settings.local.json`, and honors only the last `--settings` it is given.
What the file holds, and what happens to a `--settings` of your own (in the
command, in `cli_args`, or after `--` on `mngr create`), depends on the mode:

- Isolated mode (`isolate_local_config_dir = true`, the default, and every
  remote agent): the file is empty apart from what plugins put there, such as
  the usage recorder of `imbue-mngr-claude-usage`. mngr's hooks and
  `settings_overrides` are in the per-agent config dir's `settings.json`. When
  you pass a `--settings` of your own, mngr leaves its file out of the launch:
  Claude uses yours, and nothing in mngr's file applies. To keep both, put your
  settings in `settings_overrides` instead; they then sit in the per-agent
  `settings.json`, which the project's settings files outrank.
- Shared mode (`isolate_local_config_dir = false`): the file holds mngr's hooks
  and `settings_overrides`, and a `--settings` of your own is rejected (see
  [Config dir isolation](#config-dir-isolation-isolate_local_config_dir)).

A headless agent (`headless_claude`) is launched without the file.

## Merge intent in `settings_overrides` (`__mngr_merge`)

`settings_overrides` is folded onto a base and lands in the per-agent
`settings.json` that Claude itself reads, so it cannot use mngr's internal
`key__extend`/`key__assign` suffixes — Claude would treat `permissions__extend`
as a junk literal key. (mngr's *own* config, everything outside
`settings_overrides`, still uses those suffixes.) Instead, declare merge intent in
a single top-level `__mngr_merge` map of dotted key path -> operator, which vanilla
Claude silently ignores. A bare key **assigns**, guarded so it errors rather than
silently dropping a non-empty list/dict/set from the base (the error prints the
exact `__mngr_merge` patch to add); `"extend"` **merges** onto the base (list
concat / set union / recursive dict merge), and `"assign"` replaces without the
narrowing guard. Raw `__extend`/`__assign` suffix keys under `settings_overrides`
are a hard error pointing here.

```toml
[agent_types.claude.settings_overrides.permissions]
allow = ["Bash(npm *)"]
[agent_types.claude.settings_overrides.__mngr_merge]
"permissions.allow" = "extend"   # or "assign"
```

mngr's own hooks survive any override, since mngr needs them to track the agent's
turns: an override that assigns over a hook event (`"hooks.Stop" = "assign"`) or over
all of `hooks` replaces everything there except mngr's entries, which then follow the
user's. A bare key that would drop only mngr's hooks is therefore not a narrowing.

**macOS subscription users:** keep isolation **off**. Claude Code hashes
`CLAUDE_CONFIG_DIR` into its macOS keychain label, so an isolated agent gets a
separate copy of your credentials that goes stale as claude.ai subscription
tokens refresh, leading to auth failures. Sharing the config dir reuses the same
keychain entry as your own claude. mngr warns about this at agent-creation time
when it detects subscription credentials with isolation enabled.

**Deprecated `use_env_config_dir`:** this is the old name for the inverse of
`isolate_local_config_dir` (`use_env_config_dir = true` == `isolate_local_config_dir
= false`). It is still accepted for backward compatibility but emits a deprecation
warning; prefer `isolate_local_config_dir`. Setting both to contradictory
(non-inverse) values is an error.

## Version pinning and auto-updates

Pin the Claude Code version that gets installed, and control its background
auto-updater:

```toml
[agent_types.claude]
version = "2.1.50"      # install this exact version; provisioning verifies it
update_policy = "NEVER" # disable claude's auto-updater so the pin sticks
```

- `version` — pin the Claude Code version to install (the official installer is run
  with `bash -s <version>`); provisioning verifies the installed binary matches
  (whether or not `check_installation` is set). Default: unset (latest).
- `version_mismatch` — what provisioning does when the installed claude does not report
  the pinned `version`: `ERROR` fails the create, `WARN` logs a warning and continues on
  the installed binary. Default: `ERROR`.
- `update_policy` — govern Claude Code's background auto-updater: `NEVER` sets
  `DISABLE_AUTOUPDATER=1` in the agent environment so the installed binary stays put,
  `AUTO` leaves the auto-updater enabled, and `ASK` behaves like `AUTO` (claude has no
  interactive update flow). When unset (the default), it resolves to `NEVER`
  (auto-update disabled) so a managed agent stays on its installed version — set
  `AUTO` to opt back into Claude Code's auto-updater. Ignored when
  `isolate_local_config_dir = false` (shared) mode, where mngr leaves your claude
  environment alone. (Note: before this,
  mngr did *not* disable claude's auto-updater on local agents — it inherited your
  `~/.claude.json` `autoUpdates` value, so local agents typically auto-updated.)

## Approximate response streaming (`streaming_snapshot_interval_seconds`)

Set `streaming_snapshot_interval_seconds` to get an approximate, live view of
Claude's in-progress assistant text:

```toml
[agent_types.claude]
streaming_snapshot_interval_seconds = 0.25
```

When the value is `> 0`, a background watcher periodically writes the in-progress
assistant text to a stream buffer. When `<= 0` (the default), it does not run.

Limitations:

- The snapshot is best-effort and approximate; heading levels and code-block
  languages are not recoverable.
- The agent host must have `python3` available (provisioning fails fast otherwise).

## Waiting on you (`waiting_reason`)

`mngr list` shows a `waiting_reason` for a claude agent that is waiting:

- `PERMISSIONS` — a tool-approval prompt, a question Claude asked you (`AskUserQuestion`)
  or a plan approval (`ExitPlanMode`) is on screen during a turn, waiting for your answer.
- `END_OF_TURN` — idle, its turn complete, waiting for your next message.

With `auto_allow_permissions = true` mngr's hook approves each tool call as Claude requests
it, so the agent reads RUNNING while that tool runs. Claude still leaves some prompts to you
whatever a hook answers: a question or a plan approval reads `PERMISSIONS` at once, and any
other prompt left on screen, such as one for an MCP tool that requires your input, reads
`PERMISSIONS` once Claude sends its permission notification, a few seconds after the prompt
appears.

Without `auto_allow_permissions`, a command you approved keeps reading `PERMISSIONS` until
it finishes.

## Session title

`mngr list` reports a claude agent's `session_title`: the name Claude shows for its current session. That is
the session's custom name when it has one (set with `/rename`, `claude --name` or a hook's
`sessionTitle`, or the `<first message> (Branch)` name `/branch` gives), else the title Claude
generates after the first prompt. Claude records both in the session's transcript, and mngr's
transcript streamer writes the current session's to `status/session_title` in the agent's state dir when it
changes. A stopped agent keeps its last session title, and a new session (`/clear`) shows the previous
session's until it gets a title of its own.

An agent created by an older mngr gets this from `mngr upgrade`, and shows a session title once Claude next
writes the session's title to its transcript.
