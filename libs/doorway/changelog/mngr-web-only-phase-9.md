The doorway serves the web client, over the signed path (`specs/web-desktop-consolidation/phase_9_signed_path.md`).

- The doorway has a third listener, the signed listener, in both of its roles: the one way a web client's tab reaches a workspace's doorway. It serves `GET /doorway/v1/signed/key` and `POST /doorway/v1/signed` and nothing else. Every request is signed by the workspace's owner as `docs/signature_profile.md` says and verified before anything of it is acted on, and every answer a client acts on is signed and bound to the request it answers. The profile's cases are in `tests/vectors/signing/`, where the front end's tests read them too.

- A request to `POST /doorway/v1/signed` is one owner operation, its method and path included, padded to a fixed size and sealed to a key the doorway makes when it starts (HPKE: DHKEM(X25519, HKDF-SHA256), HKDF-SHA256, AES-256-GCM). The operation is carried out by the code that serves the owner socket, and its status and answer come back in an envelope only that request's sender can open. The listener carries `status`, `snapshot`, `catalog` and the `credentials`, `services`, `policy` and `requests` operations, and answers a 404 inside the envelope for anything else.

- On a machine the listener binds the address the agent listener binds, on port 1990, while the workspace has web access. Requests are held to root's `authorized_keys`, of which only a plain `ssh-ed25519` line with no options counts, and answers are signed with an answer key of the doorway's own: an Ed25519 key it creates on its first start, never writes over, and reads each time. New required variables: `DOORWAY_SIGNED_LISTEN_PORT`, `DOORWAY_AUTHORIZED_KEYS_PATH`, `DOORWAY_ANSWER_KEY_PATH`.

- On the user's computer one listener serves every local workspace, when the doorway is started with `DOORWAY_SIGNED_LISTEN_PORT` and `DOORWAY_ANSWER_KEY_PATH`. The audience of a request names the host, each host's web access and owner keys are in `web_access.json` in its directory, and answers are signed with a key the doorway creates at that path on its first start.

- Two owner operations, on the owner socket alone: `machine.web-access` says whether a workspace has web access, which opens and closes the listener for it, and `machine.gateway-password` gives a machine that holds none its gateway's password and refuses with `PASSWORD_ALREADY_SET` when it holds another.

- The status's `signed_listener` holds `state`, `reason`, `host_id` and `answer_key`, the public half of the doorway's answer key as an `ssh-ed25519` line.

- The machine's package starts the doorway with the three new variables, keeps the answer key in the machine's latchkey directory (`doorway_answer_key`), so that it is kept wherever the credential store is kept and a purge leaves it, accepts port 1990 from the docker bridge as it accepts 1989 and drops it from anywhere else but the machine itself, and installs `@hpke/core`, `@hpke/dhkem-x25519` and `@hpke/common` beside latchkey at the exact versions `package.json` names. The workspace refuses a release younger than 14 days, as the app's workspaces do.

- A host's or a device's id is at most 128 characters: a longer one is refused as one that is no id. One too long to name a file was answered with a 500.
