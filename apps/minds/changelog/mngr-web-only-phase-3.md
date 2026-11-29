The desktop app's front end now reaches every server through a platform layer (`frontend/src/platform`), the first step toward building the same front end for the web (`specs/web-desktop-consolidation/phase_3_front_end_seam.md`).
What a user sees stays the same, apart from the AI key case below.

- Each request the front end makes is a method of a client: the connector, a workspace, a machine, workspace lifecycle, an account's keys and records, or this computer. A platform adapter decides how each client's requests travel, and also carries the live-state feed and the page's own trace.

- A lint rule keeps every module outside `frontend/src/platform` from sending a request, naming a backend route, or importing the desktop's implementation. A backend test fails when the backend registers a route under a prefix that rule does not know.

- The backend gains two pass-through routes for the app's own page, `/ui/api/passthrough/connector/<account_id>/<path>` and `/ui/api/passthrough/workspace/<agent_id>/<service_name>/<path>`. The first forwards a request to the connector with the account's token, and the second to a service of a workspace through the local forward. Both accept the window's session cookie or the same-machine socket, require the header `X-Imbue-Studio-Passthrough: 1`, refuse a request whose `Origin` is not the app's own, and never accept the key the gateway gives an agent in a workspace. Neither is part of `/api/schema`.

- The front end's connector client is generated from a description of the connector operations it may call, checked in at `frontend/connector/front_end_api.json`. `openapi-typescript` and `openapi-fetch` are new dependencies of the front end.

- A workspace's suggestion settings, an account's notification email, a plan switch and a workspace's AI key are now read and written through those clients, and the backend routes that relayed them are removed: `/ui/api/workspaces/<agent_id>/suggestion-settings`, `/ui/api/accounts/<user_id>/notification-preferences`, `POST /accounts/<user_id>/plan` and `/settings/ai-keys/mint`.

- A workspace's AI key is created by the connector, which holds a record of the workspace. A workspace whose record has not reached Imbue Cloud yet, because its upload at create time failed and the next sync has not run, is told so and offered another try.

- The release runbook gains the step that freezes the connector operations the front end calls, for the wire-compatibility test.
