Added the doorway: one program that runs the latchkey gateway inside its own process, in place of the `latchkey gateway` process, its extension files and a machine's five shell commands. It is built on what latchkey 3.27.0 exports for embedding (`createEmbeddedGateway` and `runCli`), and depends on that release from the registry.

- On the user's computer (`doorway desktop`) it serves agents what the desktop's gateway serves, and its owner side on a socket file only the user can open, which asks no credential of a caller.

- On a workspace's machine (`doorway machine`) it serves agents on the docker bridge address and its owner side on a socket only root can open, answers the five documents a desktop sends, rebuilds its gateway without restarting, and creates the key of a machine that holds neither a key nor a credential store. A read and an apply answer the fingerprint of the machine's policy, and an apply made from another policy applies nothing (`POLICY_CHANGED`), as with the gateway's package.

- `GET /doorway/v1/status` answers the doorway's and latchkey's versions, its role, the machine's generation, whether agents are being served and why not, and the state of the credential store and of each plugin.

- A plugin latchkey cannot load is set aside and reported, and the doorway serves without it.

- `pnpm package` builds the machine's package, `imbue-doorway`, with the script that installs it. The package conflicts with `mngr-latchkey`, installs the latchkey it pins from the registry, runs the doorway under systemd, and records generation 2 on the machine.

- The script installs only on a machine marked as generation 2, and never over a policy in a format the package's doorway does not know: when the machine's `permissions-format-version` stamp is later than the build's `known_policy_format` (1, named in the manifest), it installs nothing and answers as on a machine of a newer generation, so the desktop leaves the machine alone.
