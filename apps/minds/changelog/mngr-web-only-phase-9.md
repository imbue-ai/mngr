The web client can read and change a workspace's permissions, over a signed path to the doorway that serves the workspace (`specs/web-desktop-consolidation/phase_9_signed_path.md`).

- On the web, each change is signed with the workspace's key and encrypted to its machine, and the answer is accepted only when the key the workspace's record names signed it. Settings > Permissions, the request dialog, the titlebar's count of pending requests and the notification bell are on the web. Pending requests are read from each machine every 15 seconds while the page is visible.

- On the web a service is connected by typing its credentials in, where it takes any. For one that takes a browser sign-in only, Add connection and the request dialog say it can be connected from Imbue Studio on a computer, and such a request can be denied but not approved.

- On the web a request for a computer's own feature (local files, running commands, other workspaces, device accounts) can be denied, and says it is approved from Imbue Studio on the computer it is for.

- When a permission turned off, a revocation or a disconnect made from the web is not confirmed by the machine (no answer came, one came that the machine's key did not sign, or the machine's listener refused the request before opening it), the Permissions tab says so and offers to stop the workspace.

- The web tells an agent a verdict through the workspace's own message route; a workspace on a template from before that route says the agent was not told.

- The desktop opens and closes the signed listener of the doorway that serves a workspace. A publish opens it once the share materials are written, an unpublish closes it before the connector is asked for anything, and neither fails when the doorway could not be told. Each sync pass asserts it open for every workspace the connector lists as shared, once for each host while the app runs and again after a failure, and closes one a pass asserted for a workspace that is listed no more.

- A workspace record's encrypted part names the key its workspace's doorway signs answers with (`doorway_answer_key`, set by the new action `SET_DOORWAY_ANSWER_KEY`). The web writes it when it creates a workspace. A desktop writes the machine's SSH host key as it pins it, the rotated one after it adopts the machine, and for a workspace on local Docker, Lima or Modal the key this computer's doorway signs with, while the workspace is published. A workspace whose record names none says on the web that it has to be opened once in Imbue Studio on a computer. The payload format number is unchanged, and the shared record cases cover the action and the field.

- This computer's doorway is started with a second port for its signed listener and a file for its answer key (`doorway/answer_key` in the state directory), and `mngr latchkey forward` is told the port. A local workspace's owner key, the public half of the host's own client key, is what the doorway is told may sign for it; a host still reached with a key its whole provider shares gets no web access to this computer's doorway.

- The packaged app stages the doorway's own runtime dependencies, the HPKE packages, inside the doorway it ships, at the versions the doorway pins (`scripts/doorway-dependencies.js`). The latchkey bundle around it holds latchkey alone.

- The registry row named `machine` is left out of what a workspace offers to open and to share.

- `imbue.minds.config.doorway_default.is_doorway_on_by_default_for_tier` answers whether a tier has the doorway on by default (dev and ci), for the env deploy and the pool bake to share.
