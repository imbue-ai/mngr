A codex agent's `codex app-server` daemon and its `--remote` TUI now go down together. codex's TUI does not exit when its daemon dies; it keeps showing "Reconnecting to server…". So when an out-of-memory shed (or anything else) killed the daemon, the agent still looked alive, nothing could reach it, and nothing revived it.

- When the daemon exits, its tmux window now ends the TUI, so the agent reads DONE as soon as the TUI's process is gone, and a message to it relaunches both.

- When the TUI exits, the primary window now closes the daemon's window, so a daemon nothing can reach stops holding its memory.

- The lifecycle probe also reads a live TUI with no live `codex-app-server` window as DONE, for agents still running a launch command from before this change. On their next start, existing agents' stored launch commands are upgraded to the new behavior.

When mngr starts a stopped codex agent on its way to another command (such as `mngr message --start`, `mngr connect` or `mngr exec`), or relaunches a DONE one for `mngr message --start`, it now waits until the agent can take input, as it already did for a claude agent: until the daemon takes connections and, on a local host, the TUI has opened its conversation. A TUI that never opens it is logged, and the start goes ahead. Before, the start returned before the daemon was listening, so `mngr message --start` to a stopped or DONE codex agent failed its first delivery with "could not connect to the codex app-server".
