# imbue-mngr-claude-usage

Claude data provider for `mngr usage`. It installs a tiny statusline shim into
each Claude agent so every render records usage. The `mngr usage` CLI reads and
aggregates that data (see `imbue-mngr-usage`).

## Your own status line keeps working

The shim takes the place of the `statusLine` Claude would otherwise run for the
agent -- whether it comes from `settings_overrides`, the project's
`.claude/settings.local.json` or `.claude/settings.json`, or your own Claude
settings -- and runs that command with the same JSON on stdin, so its output is
what the status line shows. Other keys of that `statusLine` block, such as
`padding` and `refreshInterval`, carry over.

The shim goes into the agent's highest-precedence settings file: the
mngr-managed `--settings` file in shared mode (`isolate_local_config_dir =
false`), so it also outranks a `statusLine` set through `settings_overrides`,
and the project's `.claude/settings.local.json` otherwise. Shared mode leaves
`.claude/settings.local.json` untouched. In a local git worktree, Claude Code
reads the main checkout's `.claude/settings.local.json` over the worktree's, so
in isolated mode a `statusLine` there takes the shim's place.

Each provision (`mngr create`, including `--reuse --update`) works the wrapped
`statusLine` out afresh, so a `statusLine` you change or remove takes effect
then. When the shim takes the place of your own `statusLine` in
`.claude/settings.local.json`, mngr keeps that block in the agent's state dir
and wraps it again on the next provision.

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
