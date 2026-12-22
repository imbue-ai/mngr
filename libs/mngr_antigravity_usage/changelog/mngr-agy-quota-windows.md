`mngr usage` shows agy's account quota windows in the `[antigravity]` section. Under a Google sign-in, the writer reports agy's 5-hour and weekly windows whenever they change, as a `rate_limits` event that carries no tokens or cost.

- The Gemini-model windows are `five_hour` and `seven_day` (labelled `gemini 5h` and `gemini 7d`), the keys the Claude and Codex sections use, so `mngr usage wait` predicates such as `five_hour.used_percentage < 50` read them too.

- The third-party-model windows are `third_party_five_hour` and `third_party_seven_day` (`third-party 5h` and `third-party 7d`).

- A window agy has not started, reports disabled, or reports as an amount with no fraction is left out; a Gemini API key has no account quota, so it shows none.
