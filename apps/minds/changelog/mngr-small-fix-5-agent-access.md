Inviting an agent: a second invite adds to what an agent has, its apps can be changed, and invites last a day and can be cancelled. Needs a workspace on a template with default-workspace-template's matching change; an older workspace keeps the invite, the list and Remove access, and is offered none of the new controls.

- An agent that joins with a second invite, from the computer it joined on before, keeps what it had and gains what the invite gives. Before, the second invite replaced the first: an agent invited to one app and then another was left with only the second, and one with the whole workspace could be cut down to an app.

- The "Full workspace" Sharing page lists every agent with what it reaches. An agent with named apps can be given apps and have apps taken away there, with no new invite; taking its last app removes it. An agent with the whole workspace can only have its access removed, and is given the whole workspace by an invite to it, never by editing.

- An app's Sharing page lists the agents that reach the app. "Remove from this app" takes an agent off that app alone, where "Revoke" used to remove all its access, and an agent with the whole workspace is shown there as that.

- An invite's code is valid for twenty-four hours instead of fifteen minutes. The "Invite an agent" section lists the invites not used yet, each with what it reaches, who created it and when it expires, with a Cancel on each, and no longer states a fixed length of time.

- On a workspace with the matching template, an agent's join is signed by its own key, so nobody can join as another agent by presenting its public key. An agent whose helper was installed before this is told to install the current one when it next joins; the instructions a new invite shows already do. Agents that have joined are unaffected.

- New routes for agents and scripts: `PATCH /api/v1/workspace-sharing/<id>/agents/<agent_id>` (`add_apps`, `remove_apps`), and `GET` and `DELETE` under `/api/v1/workspace-sharing/<id>/agents/invites`. `GET .../agents` answers `operations`, the names of what the workspace's template can do.
