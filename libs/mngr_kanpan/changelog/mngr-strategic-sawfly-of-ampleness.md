Fixed: quitting the board while a refresh was running printed `ERROR: Error processing host <id>` and wrote a false discovery error to the discovery event log. The board now lets that refresh finish before it exits, and a refresh that sees the board has quit skips its remaining steps, so quitting waits only for the agent listing or data sources a refresh was already running.

Fixed: after attaching to an agent with `enter` and detaching, quitting the board no longer leaves the attach's `Connecting to <agent>...` line and tmux's `[detached ...]` line in the terminal.
