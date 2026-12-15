New package `imbue-mngr-grok-usage`: `mngr usage` for Grok Build agents. A writer installed into each grok agent's `commands/`, which the grok supervisor starts, reports every top-level session's token totals from grok's `usage.json` under the source `grok`.

- A cloned or adopting agent counts only the tokens it used after it was created.

- Grok reports no cost, so each session is priced at xAI's list price for its model (`xai/grok-4.7`): as subscription cost (imputed) when grok ran on a sign-in, else as API cost. A model with no price shows no cost.
