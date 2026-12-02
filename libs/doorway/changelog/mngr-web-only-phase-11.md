A machine's doorway serves two more operations, `browser-state.export` and `browser-state.import`, which hand the browser a sign-in from the web left on the machine out to the next sign-in and take it back, and record whether the machine's owner keeps one. The doorway of the user's computer serves neither.

- A state is handed out at up to 2 MiB, trimmed of expired cookies and then of what the largest origins stored, and taken back at up to 4 MiB. A state that cannot be read is refused with the new code `BROWSER_STATE_UNREADABLE`.

- An operation may name its own body limit, which only `browser-state.import` does (6 MiB).

- The signed listener reads a body above 256 KiB, up to 8 MiB, only after it has checked the owner's signature over the request's headers and claimed its nonce, one such request at a time.

- Above 64 KiB an envelope is padded to the next multiple of 64 KiB instead of by doubling.
