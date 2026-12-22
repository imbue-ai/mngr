# imbue-mngr-antigravity-usage

Antigravity data provider for `mngr usage`. It records the token usage and the account quota windows of mngr's
`antigravity` agents (`imbue-mngr-antigravity`) and aggregates them for `mngr usage` (see `imbue-mngr-usage`), which
shows them as an `[antigravity]` section.

## Installation

```bash
mngr plugin add imbue-mngr-antigravity-usage
```

It needs `imbue-mngr-antigravity` and `imbue-mngr-usage`. An antigravity agent records usage once it is provisioned
with the plugin installed: an agent created after the install, or an older one from its next
`mngr create <name> --reuse --update`, counting from then on. `mngr upgrade` updates the writer of an agent that has
one, and installs none.

## What gets captured

mngr already decodes each agy conversation into the agent's raw transcript, where every model request is a planner
record carrying the request's token counts and model. A writer that the antigravity agent's background supervisor
runs reads the new records every 5 seconds and reports one entry per request, so `mngr usage` can trail agy by a few
seconds. Destroying the agent on an online host decodes the transcript and runs the writer once more first.

- **Sessions:** one per top-level agy conversation (one per `/new`). A subagent's requests count in the session of
  the conversation that started it.
- **Tokens:** input (without the cached part), output (thinking included), cache reads and cache writes, per request
  as agy records them.
- **Model:** each request's own model, as `gemini/<model>` for a Gemini model (`gemini/gemini-4-neon`) and as
  `anthropic/<model>` for a Claude model. Any other model is reported with no model and no price.
- **Cost:** estimated from each request's tokens at the model's list price. A model `mngr usage` has no price for
  shows no cost, never `$0`. A higher rate for a prompt past 200k tokens, where a model has one, is not modelled.
- **Subscription or API cost:** a request counts as API cost when the agent's agy `settings.json` sets
  `modelProvider` to `gemini` (a Gemini API key), and as subscription cost (imputed) otherwise: a Google sign-in, and
  also Application Default Credentials (`AGY_ADC_AUTH`).
- **Clones and adoptions:** an agent records the time it is provisioned and counts only requests made after it, so
  an agent created with `--from` or `--adopt` does not count the conversation history it starts with.
- **Quota windows:** under a Google sign-in, agy reports the account's 5-hour and weekly quota windows to mngr's
  statusLine script, and the writer reports them whenever they change. The Gemini-model windows show as `five_hour`
  and `seven_day` (labelled `gemini 5h` and `gemini 7d`), the keys the Claude and Codex sections use, so a
  `mngr usage wait` predicate such as `five_hour.used_percentage < 50` reads them too; the third-party-model windows
  show as `third_party_five_hour` and `third_party_seven_day` (`third-party 5h` and `third-party 7d`). A window agy
  has not started, reports disabled, or reports as an amount with no fraction is left out, and a Gemini API key has
  no account quota, so it shows none. An agent that an older mngr created reports them after `mngr upgrade <name>`.

## Limits

- agy reports its quota windows only when an agent changes state, so quota that agy uses outside mngr shows once an
  antigravity agent next does.
- agy's statusLine carries no cost under a Google sign-in, and its context-window token total is the size of the
  context rather than what was billed, so neither is used.
- On a Gemini API key, agy also sends a small title request for each new conversation; its transcript does not record
  that request, so it is not counted.
