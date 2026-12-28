# Changelog - mngr_usage

A concise, human-friendly summary of changes for the `mngr_usage` library. Entries are categorized using the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) categories: Added, Changed, Deprecated, Removed, Fixed, Security.

For the full, unedited changelog entries, see [UNABRIDGED_CHANGELOG.md](UNABRIDGED_CHANGELOG.md).

## [Unreleased]

### Added

- Added: Pricing for `xai/grok-4.7` and `xai/grok-4.6` ($2 input, $6 output, $0.50 cache read per million tokens) and `xai/grok-4.5` ($0.30 cache read); prompts over 200k tokens are priced at the base rate.
- Added: `usage_final_pass_scripts` hook: destroying an agent on an online host runs each named script once with `--single-pass` before preserving its usage, so a stopped or idle agent's final reading is kept.
- Added: Pricing for the Gemini models Antigravity runs (`gemini/gemini-4-neon`, `gemini-4-carbon`, `gemini-4-argon`, `gemini-4-hydrogen`, `gemini-3.8-flash`) at litellm's list price; the over-200k-token rate is not modelled.
- Added: Pricing for the codex models (`gpt-6.3-astra`, `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-terra`, `gpt-6-sol`, `gpt-6-luna`, `gpt-5.6-sol`, `gpt-5.6-terra`, `gpt-5.6-luna`, `gpt-5.5`, `gpt-5.4`, `gpt-5.4-mini`, `gpt-daybreak-blue-latest`, `gpt-daybreak-red-latest`) under `openai/<model>` at litellm's list price; the over-272k-token rate is not modelled and `codex-auto-review` stays unpriced.
- Added: Pricing for `anthropic/claude-opus-5-6` ($4/$20 per MTok) and `anthropic/claude-sonnet-5-6` ($2/$10); fast-mode requests on either stay unpriced.
- Added: JSON, JSONL and template output and the `mngr usage wait` context carry `observed_at` in each window and `last_event_at` in `subscription_cost` and `api_cost`.

### Changed

- Changed: `mngr usage`'s human output omits rate-limit windows whose reset time has passed and sections left with nothing to show. JSON, JSONL, template output and `mngr usage wait` still include reset windows.
- Changed: `mngr usage`'s human output shows the age of each cost and window line's own data, once in the section header when they all agree.
- Changed: `--stale-after` and `stale_after_seconds` only set `is_stale`; the "snapshot last updated X ago" warning is gone.

### Fixed

- Fixed: Prompt-cache writes on a model with no cache-write rate are priced at its input rate, as litellm bills them, instead of as free; `model_prices.toml` omits such rates and rejects a stated 0.

## [v0.3.0] - 2026-12-14

### Added

- Added: Claude Fable 5.2 (`anthropic/claude-fable-5-2`) pricing ($8 input, $40 output, $10 cache write, $0.20 cache read per million tokens; fast mode at twice those).

### Changed

- Changed: The window sitter and task dispatcher cron recipes count `RUNNING_BACKGROUND` agents as working.

## [v0.2.1] - 2026-10-28

## [v0.2.0] - 2026-10-22

### Added

- Added: `anthropic/claude-fable-5` pricing ($10 / $50 per 1M input / output tokens) in the usage pricing table, so token-only usage sources report cost for Claude Fable 5 instead of showing it as unpriced.
- Added: Pricing for `anthropic/claude-opus-5`, `anthropic/claude-opus-5-5`, `anthropic/claude-sonnet-5-5`, `anthropic/claude-haiku-5-5`, `anthropic/claude-fable-5-1`, `openai/gpt-6-astra` and `openai/gpt-6.1-sol`, so token-only usage on them is priced.
- Added: Fast-mode pricing: `compute_cost` takes `is_fast_mode`, applying `FAST_MODE_PRICE_MULTIPLIER` (2x) for models in `FAST_MODE_MODELS` and reporting null for others. The default is unchanged.

### Changed

- Changed: Per-token prices live in a committed `model_prices.toml` shipped beside the pricing code instead of inline in `pricing.py`; a zero rate is rejected when the table is read.
- Changed: New usage archives record identity and copy outcomes in the shared core manifest instead of a separate usage metadata sidecar; legacy archives are still read.

### Fixed

- Fixed: Usage preservation uses mngr's host-aware archive destination, so a cross-host agent identity collision no longer overwrites an existing preserved archive; a preserved `data.json` naming no usable agent is reported instead of silently omitting that agent's spend.

## [v0.1.6] - 2026-06-18

## [v0.1.5] - 2026-06-16

### Added

- Added: `mngr usage` generalized beyond Claude — usage sources that report token counts rather than a pre-computed dollar cost can be priced centrally via the new `TokenSnapshot` data type and `pricing.compute_cost`. Anthropic prices mirror `apps/modal_litellm`; OpenAI / Codex prices (`gpt-5.x`, `*-codex`, `o3`/`o4-mini`, ...) are mirrored from litellm directly and pinned by a `litellm_pricing_test`. An unknown model resolves to no estimate (rather than a misleading `$0`).
- Added: New reader hook `aggregate_usage_source` (contributed via `register_hookspecs`) so a usage plugin can ship its own reader. Three reusable aggregation utilities are provided: `aggregate_process_cumulative` (existing Claude strategy), `aggregate_session_cumulative` (each `session_id` its own cumulative counter — e.g. Codex), and `aggregate_session_incremental` (each event reports one message's own cost/tokens, summed per session — e.g. OpenCode and pi). The session strategies derive cost from tokens when the harness reports none, flagging each session `REPORTED` vs `ESTIMATED`. The reader dispatches to whichever plugin claims a source, falling back to process-cumulative.

### Changed

- Changed: `mngr usage` JSON / CEL surface now exposes the token side too, mirroring the cost split — `subscription_tokens` / `api_tokens` aggregates, an `is_estimated` flag inside each `*_cost` block (true when any contributing session's dollars were token-derived), and per-session `tokens` / `model` / `cost_provenance`. The human `api cost:` line is marked `(estimated)` when its dollars came from tokens, and the `subscription cost:` line is marked `(imputed, estimated)` in the same case.
- Changed: The reader hook (`aggregate_usage_source`) and the shared `aggregate_*` functions now take typed `UsageEvent`s (parsed once at the read boundary via the new public `parse_usage_events`) rather than raw event dicts. `UsageEvent` moved to `data_types`; reading an events file (`parse_events_from_content`) now yields typed events directly. A window key that collides with a reserved source-level CEL field (e.g. a writer emitting a window named `api_cost`) now raises instead of silently clobbering that field. The `gather_usage_snapshots` / `wait_for_usage` library functions no longer carry default arguments — callers pass every parameter explicitly.

### Removed

- Removed: `aggregate_events_to_snapshots` from the production reader (the dispatch path supersedes it); it survives only as a test helper.

## [v0.1.4] - 2026-06-16

## [v0.1.3] - 2026-06-15

## [v0.1.2] - 2026-06-13

### Added

- Added: `mngr usage` and `mngr usage wait` now preserve and read back usage from destroyed agents. When an agent (or its whole host) is destroyed, its `events/<source>/usage` directories (plus its `data.json`, for filtering) are copied to `<local_host_dir>/preserved/<agent-name>--<agent-id>/` before the state directory is deleted — the same place `mngr_claude` preserves session files. For remote agents the files are pulled to the local machine so they survive host destruction. By default `mngr usage` (and `mngr usage wait`) fold preserved usage back into their output so destroyed agents' spend still counts toward cost totals and rate-limit windows; preserved agents honor the same `--provider` / `--project` / `--local` / label / CEL filters as live agents (evaluated against their preserved `data.json`). A new `preserve_on_destroy` usage-plugin config option (default `true`) controls preservation; pass `--no-preserved` to consider only live agents.

## [v0.1.1] - 2026-06-08

### Added

- Added: macOS LaunchAgent section in `docs/cron_recipes.md` as the recommended alternative to `cron` on macOS. cron jobs run outside the GUI (Aqua) login session and can't reach the login Keychain (where Claude Code stores credentials), so cron-launched agents come up "Not logged in". A user LaunchAgent loaded into the Aqua session has Keychain access and authenticates normally. Includes a plist skeleton (`StartInterval`, `EnvironmentVariables` PATH, log paths), `launchctl bootstrap`/`bootout` commands, and the runs-only-while-logged-in tradeoff.
- Added: Auto-discovered as a publishable package by the release tooling; will be offered for first publication to PyPI on the next release.

### Changed

- Changed: Cron automation recipes doc (`docs/cron_recipes.md`) refined — `warm-window.sh` and `dispatch-task.sh` now `cd "$PROJECT_DIR"` before creating an agent (cron starts in `$HOME`, usually not a git repo, and mngr resolves project-scoped config from the cwd's git worktree root); dropped now-redundant `--from ":$PROJECT_DIR"` from `dispatch-task.sh`; clarified that `warm-window.sh` does no real work so its `PROJECT_DIR` can be any git repo already trusted in Claude Code. Reworked the Scheduling section so the `PATH` note covers both Linux (`/usr/bin` via apt) and macOS (`/opt/homebrew/bin` via Homebrew) around a single cron example.

## [v0.1.0] - 2026-06-05

### Added

- Added: `mngr usage` per-session cost aggregation with separate `subscription_cost` / `api_cost` aggregates, `--since`, `--detail`, and CEL/format-template surfaces; cost tracking now works for direct `ANTHROPIC_API_KEY` users.
- Added: New `docs/cron_recipes.md` "cron automation recipes" doc (linked from the README) with worked examples of driving `mngr` from cron using check mode (`mngr usage --format json`) rather than the blocking `mngr usage wait`, plus a shared `spare-capacity.sh` helper (exit 0 when the 5h window still has budget and the week is under pace). Worked examples cover: using up an about-to-expire 5h window via a dedicated agent's full lifecycle, warming a fresh 5h window early so it resets partway through your work, and dispatching a queue of task files capped by a shared `queue=live` label.
- Added: The usage plugin contributes its cron-recipes documentation as a `mngr help usage_cron_recipes` topic via mngr's new `register_help_topics` hook. The topic body is the plugin's `cron_recipes.md`, shipped inside the wheel via `force-include`, and its `DocFile` carries a GitHub `source_url` so relative links (e.g. `[Waiting on a predicate](../README.md#waiting-on-a-predicate)`) are rewritten to clickable absolute GitHub URLs in an interactive terminal.

### Changed

- Changed: Added to the release tooling's publish graph (`scripts/utils.py`); will be offered for first publication to PyPI on the next release. Stale `imbue-mngr==0.2.6` pin in `pyproject.toml` is realigned to the current `0.2.10`. No runtime change.

## [v0.2.8] - 2026-05-13

### Added

- Added: New `mngr usage` command reporting Claude Code's rolling 5h / 7d / overage quota usage with `human`/`json`/`jsonl` formats and the standard agent-filter flags.
- Added: New `mngr usage wait --until <CEL>` command that blocks until a usage snapshot matches a predicate, with exit codes mirroring `mngr wait`.
