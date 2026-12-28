# Unabridged Changelog - mngr_antigravity_usage

Full, unedited changelog entries consolidated nightly from individual files in `libs/mngr_antigravity_usage/changelog/`.

For a concise summary, see [CHANGELOG.md](CHANGELOG.md).

## 2026-12-27

Test-only: the quota-window tests follow `mngr usage`, whose section header carries the age its lines share and whose windows each carry `observed_at`.

## 2026-12-22

`mngr usage` shows agy's account quota windows in the `[antigravity]` section. Under a Google sign-in, the writer reports agy's 5-hour and weekly windows whenever they change, as a `rate_limits` event that carries no tokens or cost.

- The Gemini-model windows are `five_hour` and `seven_day` (labelled `gemini 5h` and `gemini 7d`), the keys the Claude and Codex sections use, so `mngr usage wait` predicates such as `five_hour.used_percentage < 50` read them too.

- The third-party-model windows are `third_party_five_hour` and `third_party_seven_day` (`third-party 5h` and `third-party 7d`).

- A window agy has not started, reports disabled, or reports as an amount with no fraction is left out; a Gemini API key has no account quota, so it shows none.

## 2026-12-20

New package `imbue-mngr-antigravity-usage`: `mngr usage` for antigravity (agy) agents, shown as an `[antigravity]` section. A writer installed into each antigravity agent's `commands/` and started by the antigravity supervisor turns every model request in mngr's raw agy transcript into a `cost_snapshot` event under the source `antigravity`.

- Each request is priced at its model's list price (`gemini/<model>`, or `anthropic/<model>` for a Claude model); a model with no price shows no cost rather than $0.

- A request counts as API cost when the agent's agy settings set `modelProvider` to `gemini`, and as subscription cost (imputed) otherwise.

- A subagent's requests count in its root conversation's session, and an agent created with `--from` or `--adopt` counts only the requests made after it was created.

- `mngr upgrade` updates the writer of an agent that has it, and destroying an agent runs the transcript streamer and the writer once more first.
