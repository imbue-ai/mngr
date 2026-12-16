# imbue-mngr-grok-usage

Grok Build data provider for `mngr usage`. It records the token usage of mngr's `grok` agents (`imbue-mngr-grok`)
and aggregates it for `mngr usage` (see `imbue-mngr-usage`).

## Installation

```bash
mngr plugin add imbue-mngr-grok-usage
```

It needs `imbue-mngr-grok` and `imbue-mngr-usage`. A grok agent records usage once it is provisioned with the plugin
installed: an agent created after the install, or an older one from its next
`mngr create <name> --reuse --update`, counting from then on. `mngr upgrade` updates the writer of an agent that has
one, and installs none.

## What gets captured

Grok keeps each session's token totals in the session's `usage.json`, and its hooks carry no token counts. A writer
that the grok agent's background supervisor runs reads that file every 5 seconds for every top-level session of the
agent (one per `/new`), so `mngr usage` shows one session for each and can trail grok by up to 5 seconds.

- **Tokens:** input (without the cached part), output (reasoning included), cache reads and cache writes, as grok
  counts them. A subagent's tokens are in its parent session's totals.
- **Model:** the session's primary model, as `xai/<model>` for a grok model (`xai/grok-4.7`) and as grok names it
  otherwise. All of a session's tokens are priced at that model's rate.
- **Cost:** grok reports none, so `mngr usage` prices the tokens at xAI's list price for the model. A model
  `mngr usage` has no price for, such as another provider's model picked in grok, shows no cost, never `$0`. xAI
  bills every token of a request whose prompt reaches 200k tokens at twice the listed rate, which `mngr usage`
  does not model.
- **Subscription or API cost:** a session counts as subscription cost (imputed) when grok's credential file held a
  sign-in as grok started, and as API cost otherwise. A session that grok added to under both takes the credential
  of the last start that added to it, and a custom model with its own key (`api_key` or `env_key` in its
  `[model.<id>]` table) used while signed in counts as subscription cost.
- **Clones and adoptions:** a cloned (`--from`) or adopting (`--adopt`) agent starts with a copy of a session that
  already holds the source's totals. The agent counts only what it used after it was created.
