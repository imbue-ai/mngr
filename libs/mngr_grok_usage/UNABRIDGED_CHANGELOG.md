# Unabridged Changelog - mngr_grok_usage

Full, unedited changelog entries consolidated nightly from individual files in `libs/mngr_grok_usage/changelog/`.

For a concise summary, see [CHANGELOG.md](CHANGELOG.md).

## 2026-12-15

New package `imbue-mngr-grok-usage`: `mngr usage` for Grok Build agents. A writer installed into each grok agent's `commands/`, which the grok supervisor starts, reports every top-level session's token totals from grok's `usage.json` under the source `grok`.

- A cloned or adopting agent counts only the tokens it used after it was created.

- Grok reports no cost, so each session is priced at xAI's list price for its model (`xai/grok-4.7`): as subscription cost (imputed) when grok ran on a sign-in, else as API cost. A model with no price shows no cost.

`mngr upgrade` updates the usage writer (`grok_usage.sh` and `grok_usage_writer.py`) of a grok agent that has it, and keeps the token totals the agent started with. An agent without the writer still gets it only from `mngr create --reuse --update`.

Destroying a grok agent on an online host runs the usage writer once before its usage is preserved, so the reading the writer's poll had not yet picked up is kept.
