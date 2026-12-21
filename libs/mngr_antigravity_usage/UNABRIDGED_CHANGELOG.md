# Unabridged Changelog - mngr_antigravity_usage

Full, unedited changelog entries consolidated nightly from individual files in `libs/mngr_antigravity_usage/changelog/`.

For a concise summary, see [CHANGELOG.md](CHANGELOG.md).

## 2026-12-20

New package `imbue-mngr-antigravity-usage`: `mngr usage` for antigravity (agy) agents, shown as an `[antigravity]` section. A writer installed into each antigravity agent's `commands/` and started by the antigravity supervisor turns every model request in mngr's raw agy transcript into a `cost_snapshot` event under the source `antigravity`.

- Each request is priced at its model's list price (`gemini/<model>`, or `anthropic/<model>` for a Claude model); a model with no price shows no cost rather than $0.

- A request counts as API cost when the agent's agy settings set `modelProvider` to `gemini`, and as subscription cost (imputed) otherwise.

- A subagent's requests count in its root conversation's session, and an agent created with `--from` or `--adopt` counts only the requests made after it was created.

- `mngr upgrade` updates the writer of an agent that has it, and destroying an agent runs the transcript streamer and the writer once more first.
