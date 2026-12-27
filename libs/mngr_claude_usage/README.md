# imbue-mngr-claude-usage

Claude data provider for `mngr usage`. It installs a tiny statusline shim into
each interactive Claude agent so every render records usage. The `mngr usage`
CLI reads and aggregates that data (see `imbue-mngr-usage`).

## Your own status line keeps working

The shim takes the place of the `statusLine` Claude would otherwise run for the
agent -- whether it comes from `settings_overrides`, the project's
`.claude/settings.local.json` or `.claude/settings.json`, or your own Claude
settings -- and runs that command with the same JSON on stdin, so its output is
what the status line shows. Other keys of that `statusLine` block, such as
`padding` and `refreshInterval`, carry over.

mngr learns which `statusLine` that is from Claude itself: at provision it runs
`claude` once on the agent's host, in the agent's work dir, with a query that
sends no prompt and fires no hooks. If `claude` is there but fails to answer,
provisioning fails with an error that says how to turn the recorder off.

The shim goes into the `--settings` file mngr passes to Claude (see "mngr's own
`--settings` file" in the `imbue-mngr-claude` README). mngr passes that file
always in shared mode (`isolate_local_config_dir = false`), and in isolated mode
(`isolate_local_config_dir = true`, the default) unless you pass a `--settings`
of your own. Claude ranks the file above your user settings and the project's
settings files. That includes the main checkout's `.claude/settings.local.json`,
which Claude Code reads over the worktree's own for an agent in a git worktree.
With the shim there, the project's `.claude/settings.local.json` stays
untouched.

Each provision (`mngr create`, including `--reuse --update`) works out afresh
which `statusLine` to wrap and where the shim goes, so a `statusLine` you change
or remove takes effect then. An agent created by an older mngr has its shim in
the work dir's `.claude/settings.local.json`.
`mngr create <name> --reuse --update` puts the shim in mngr's file, which
outranks that one, and leaves the old entry there for you to remove.

## When usage is not recorded

`mngr usage` can miss an agent in two cases:

- **An isolated-mode agent launched with your own `--settings`** (in the
  command, in `cli_args`, or after `--` on `mngr create`). Claude honors only
  the last `--settings` it is given, so mngr leaves its file out of the launch
  and the shim goes into the work dir's `.claude/settings.local.json` instead.
  Two things stop it recording there:
  - `.claude/settings.local.json` (the work dir's or, for a git worktree, the
    main checkout's) already sets a `statusLine`. mngr leaves it in place,
    installs no shim and logs a warning that names the agent.
  - Your `--settings` sets a `statusLine`. Claude runs that one, never the shim.

  To record usage, put the settings in the agent type's `settings_overrides`
  instead of `--settings`; the shim then goes into mngr's file.
- **A host where mngr finds no `claude` at provision.** It looks on the `PATH`
  and in `~/.local/bin`, where the Claude Code installer puts it. With no Claude
  to ask, mngr installs no shim and logs a warning that names the agent. Install
  Claude Code on the host, then run `mngr create <name> --reuse --update`.

Headless agents (`headless_claude`, which `mngr ask` runs) render no status
line, so they get no shim and record no usage.

## What gets captured under each auth mode

What the Claude Code statusline reports depends on how the user is authenticated:

| Field         | Pro/Max subscription                                | API key (ANTHROPIC_API_KEY) |
| ------------- | --------------------------------------------------- | --------------------------- |
| `rate_limits` | Present after the first API response of the session | Not emitted at all          |
| `cost`        | Present                                             | Present                     |
| `session_id`  | Present                                             | Present                     |

So `mngr usage` shows rate-limit windows only for subscribers, but
cost-per-session works under both auth modes. The presence/absence of
`rate_limits` classifies each Claude Code process as `SUBSCRIPTION` (cost is
imputed by Claude Code, not billable) or `API_KEY` (real billable spend), and the
two aggregates are exposed separately: `api_cost.total_cost_usd > 5.0` predicates
real spend, while `subscription_cost.total_cost_usd > 50.0` predicates imputed
value received under a flat subscription.

## Caveat: multiple Pro/Max accounts share the `claude` source

If multiple Pro/Max accounts contribute to the same `claude` source, `mngr usage`
cannot tell them apart -- the statusline payload has no per-account identifier.
The rate-limit reading reflects whichever account rendered most recently, and the
`subscription_cost.*` aggregate sums across accounts. Per-session records in
`sessions[]` stay correct individually, and subscription vs. API-key modes stay
distinguishable, but two Pro/Max accounts cannot be separated.

If you run multiple
Claude Code sessions logged into different Pro/Max accounts, treat the aggregated
`mngr usage` view as ambiguous across accounts.
