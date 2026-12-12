- `mngr latchkey forward` resolves each host's gateway route once, shared by all of the host's agents, rather than once per agent. After a SIGHUP, a desktop client with hundreds of agents sent the connector one `GET /workspaces` per agent.

- A SIGHUP that leaves the provider set unchanged (a session refreshed, synced SSH material written) keeps the forward's providers and resolved routes instead of rebuilding them.

- A host whose desktop->VPS tunnel keeps failing has its provider's listing refreshed once per failure episode, not once per agent per discovery cycle; a tunnel that succeeds again starts a new episode.
