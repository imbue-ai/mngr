# imbue-mngr-usage

`mngr usage` -- agent-agnostic CLI for rolling-window usage / quota and cost data.

`mngr usage` surfaces usage data for your agents in human / json / jsonl /
format-template output. It aggregates per source: rate-limit windows collapse
freshest-wins (an account-level counter), while cost is grouped per session and
filtered to a recency window. When multiple agent types contribute, each renders
as its own `[source]` section in human output and as an entry in the JSON
`sources` array.

## Destroyed agents

A destroyed agent's usage still counts. Before an agent (or its host) is
deleted, its usage data is preserved locally (for remote agents the files are
pulled to the local machine). This is on by default; set `preserve_on_destroy`
to `false` on the `usage` plugin config to discard usage on destroy.

On an online host, the agent's usage is read one last time before it is
preserved, so a stopped or idle agent's final reading is kept; an agent
destroyed mid-turn can still miss what it spends while being destroyed, and a
host destroyed whole or while offline keeps only the usage already written.

`mngr usage` reads these preserved files back by default. Pass `--no-preserved`
(on `mngr usage` and `mngr usage wait`) to consider only live agents.

## Filtering by event age

Pass `--since DURATION` (e.g. `--since 1h`, `--since 7d`) on `mngr usage` or
`mngr usage wait` to restrict the per-session cost aggregation by age. Sessions
whose last event is older than `--since` are dropped from `sessions[]` and from
the per-mode aggregates. Default is 24h, configurable via the `since_seconds`
option on the `usage` plugin config.

`--since` only shapes the cost surface. Rate-limit windows always reflect the
freshest reading across all agents.

`--stale-after` is not an age filter: it only sets when a source is reported as
`is_stale` (see [Age of the data](#age-of-the-data)).

## Output formats

- `mngr usage` (human summary: per source, per-mode cost line(s) and a line per window that has not reset yet, with the age of the data)
- `mngr usage --detail` (human + per-session breakdown lines)
- `mngr usage --format json` (summary JSON: per-mode aggregates `subscription_cost` and `api_cost`, `session_count` plus per-mode counts, windows)
- `mngr usage --format json --detail` (JSON with `sessions[]` per source; each session carries a `cost_mode` tag)
- `mngr usage --format jsonl`
- `mngr usage --format '5h:{five_hour.used_percentage}%/{seven_day.used_percentage}%'`

`--detail` is independent of `--verbose` (which controls log level); it toggles
only the per-session breakdown surfaces.

The human output prints one section per source:

```
[claude]
subscription cost (imputed): $12.40 across 1 session in last 1d (3h ago)
api cost: $0.75 across 1 session in last 1d (10s ago)
5h: 61% used, resets in 1h 49m (3h ago)
7d: 33% used, resets in 7h 49m (3h ago)

[codex] (37m ago)
subscription cost (imputed, estimated): $0.42 across 2 sessions in last 1d
5h: 2% used, resets in 2h 40m
7d: 0% used, resets in 6d 21h
```

It leaves out a window whose reset time has passed, and prints no section for a
source left with no window and no cost in the `--since` window. The JSON, JSONL
and format-template output and `mngr usage wait` keep those windows
(`seconds_until_reset` is 0), so scripts can tell that a window has reset.

## Age of the data

Every cost line and window line has the age of its own data:

- a cost line: the newest usage event among that mode's sessions in the
  `--since` window;
- a window line: the reading the window came from.

When the cost and window lines of a section all show the same age, the section
header carries it once and they carry none, as `[codex]` does above. Otherwise
the header carries none and each of them ends with its own, as `[claude]` does
above: an agent on an API key reported 10 seconds ago, and the windows were
read 3 hours ago.

An age of a minute or more is given in whole minutes, and ages are compared as
printed: two events 20 seconds apart that both print `20m ago` share the
header. A `--detail` session line always ends with its own age.

The JSON, JSONL and format-template output and the `mngr usage wait` context
give these times as Unix timestamps:

- `updated_at`: the source's newest usage event;
- `subscription_cost.last_event_at` and `api_cost.last_event_at`: the newest
  usage event among that mode's sessions in the `--since` window (null, or
  empty in a format template, when the mode has no session);
- `observed_at` in each window (`five_hour.observed_at`): when the window was
  read.

The JSON, JSONL and format-template output also carry `is_stale`. It is true
when `updated_at` is older than `--stale-after` (default 5 minutes,
configurable via the `stale_after_seconds` option on the `usage` plugin
config), or when one of the source's windows has passed its reset time.
`--stale-after` affects nothing else.

## Waiting on a predicate

`mngr usage wait --until <CEL>` blocks until at least one source's CEL context
satisfies every `--until` expression, then exits 0. Composable with shell:

```
mngr usage wait --until 'five_hour.elapsed_percentage > 75 && five_hour.used_percentage < 50' \
  && mngr message my-agent "ok, kick off the next batch"
```

The CEL context per source mirrors one entry of `mngr usage --format json`'s
`sources` array. Each window exposes fields like `used_percentage`, `resets_at`,
`window_seconds`, `label`, `observed_at`, plus derived `seconds_until_reset`,
`elapsed_seconds`, and `elapsed_percentage` (the last two are absent on
variable-duration windows like Claude's overage). Cost is split by auth mode
and never lumped:
`subscription_cost.*` aggregates sessions on a Claude.ai Pro/Max subscription
(cost is imputed by Claude Code -- the user pays a flat subscription), and
`api_cost.*` aggregates sessions on a direct API key (real billable spend). For
example, `api_cost.total_cost_usd > 20.0` means "I've spent more than $20 of real
API money across recent sessions". `session_count` is the total across both
modes; `subscription_session_count` and `api_session_count` break it down. For a
per-session predicate, index `sessions[]` directly (e.g.
`sessions[0].cost.total_cost_usd > 5`).

Exit codes mirror `mngr wait`: 0 matched, 1 error, 2 timeout. Default poll
interval is 30s; use `--interval` for tighter cadence. To restrict matching to a
specific source, use the top-level `source` field in CEL (e.g.
`--until 'source == "claude" && five_hour.used_percentage < 50'`).

## Polling from cron (check mode)

For recurring automation, let `cron` own the cadence: poll the plain
`mngr usage --format json` snapshot on a schedule and branch in the shell. See
[cron automation recipes](https://github.com/imbue-ai/mngr/blob/main/libs/mngr_usage/docs/cron_recipes.md) for worked examples.
