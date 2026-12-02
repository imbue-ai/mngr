The desktop app now tells a workspace it can open its bug report, with a new optional `opensHelp` field on the `minds:embedder-capabilities` message (embed contract v21). A workspace shows its Report a bug buttons only to an embedder that says so, so the hosted web client, which does not yet open the bug report, shows none.

- A workspace's Report a bug attaches the failure it was pressed on: `minds:open-help` takes an optional `errorDetails` (the sentence the user saw and the details under it, at most 16384 characters), which the report form shows under "Details attached to this report" and sends with the report, as the desktop app's own error displays do.

- Get help opened from a workspace offers "Have an agent help fix the problem" while that workspace is responding, as the titlebar's bug button does, instead of always calling it unavailable.
