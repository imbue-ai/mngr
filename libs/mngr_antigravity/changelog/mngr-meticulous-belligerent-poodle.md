An Antigravity agent's `statusline.sh` no longer starts an endless chain of copies of itself. The chain filled a Studio box's memory and CPU until Studio was killed, and came back each time Studio revived the agent.

- mngr's own `statusLine` command is never recorded as the user's statusLine to compose, whichever settings carry it.

- `statusline.sh` exits at once when a user statusLine it runs starts it again, so an agent that already recorded mngr's command stops looping once `mngr upgrade` rewrites its scripts.

- An agent created from a shell inside another agy agent (as Studio's task launcher does) reads the user's own `~/.gemini` settings, oauth token and `--adopt` conversation store, not the parent agent's per-agent home, so it no longer inherits the parent's permissions and model or loses its sign-in when the parent is destroyed. agy is launched with the user's home in `MNGR_AGY_USER_HOME`; a parent agent an earlier mngr created does not pass it.

- agy launches when the `PATH` it starts from contains a space, such as `/Applications/Sublime Text.app/Contents/SharedSupport/bin`.
