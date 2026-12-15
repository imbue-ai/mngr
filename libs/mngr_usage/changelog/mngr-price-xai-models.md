xAI's Grok models are priced: `xai/grok-4.7` and `xai/grok-4.6` at $2 input, $6 output and $0.50 cache read per million tokens, and `xai/grok-4.5` at $2/$6 with $0.30 cache reads; xAI bills no cache write. These are the rates xAI publishes, and litellm's map states the same. Before, a usage source reporting tokens on one of these models recorded the session as unpriced.

xAI bills a request whose prompt reaches 200k tokens at twice these rates for every token, which the flat table cannot express, so such a request is priced at the lower rate.
