The doorway serves the owner's operations, on a machine and on the user's own computer and a machine keeps the permission requests of its agents (`specs/web-desktop-consolidation/phase_8_owner_operations.md`, steps 8a and 8b).

- New routes on the owner side, under `/doorway/v1/`: `snapshot` and `catalog` (what the machine holds, without any credential, and what its latchkey and plugins support), `credentials/add`, `credentials/clear` and `credentials/check`, `services/register` and `services/remove`, `policy/grant`, `policy/toggle` and `policy/revoke`, and on a machine `devices/announce` and `devices`. Each change is carried out whole on the machine, one at a time, answers the snapshot it left, and may be delivered twice without harm.

- The status names the operations a doorway serves (`operations`) and the version of its catalog (`catalog_version`).

- A refusal is `{code, error, detail}`, with a fixed set of codes, on every owner route.

- On the user's own computer a request names the workspace's host in the header `X-Doorway-Host`, and the doorway is told where each host's policy is by a new required variable, `DOORWAY_HOSTS_DIRECTORY`.

- The answer to the `read-state` document gains an `OPERATIONS` line, by which a desktop knows which state the machine changes itself.

- The package carries the catalog of services and of the pinned plugins' services (`dist/data/`), held identical to the copies in `libs/mngr_latchkey` by a test there.

- A machine's policy is format 2: it holds the grants for third-party services, and no grant for a computer's own features. A format 1 policy is migrated when the doorway starts, and the grants it drops are kept beside it and answered by the snapshot as `grants_before_split`, from which each computer takes its own.

- New `policy/route` (which connected computer a service's calls leave through, or none), `requests` (the pending requests and the verdicts of the last 24 hours) and `requests/resolve` (a verdict, and with an approval the grant, written in one step; the same verdict sent again succeeds, and the other verdict is then refused with `REQUEST_RESOLVED`).

- An agent's request is filed with, kept by and withdrawn at the machine's doorway, with no computer connected. A machine answers an agent's read of its own policy (`GET /permissions/self`) itself, and forwards the one that names a computer to that computer, which answers what it shares. The doorway tells each connected desktop that the requests changed (`POST /permission-requests/changed` through its tunnel), and an owner can follow the changes on `GET /doorway/v1/requests/follow`.

- A machine's doorway writes what the package keeps in latchkey's `config.json` when it starts (the built-in service it hides, the registrations of its additional services), since no desktop sends it a config.

- A machine whose policy is format 2 does not answer the policy in the `read-state` document, only its stamp and its fingerprint, so a desktop build from before format 2 cannot take it for the policy its own gateway enforces.

- A machine's doorway refuses a pushed policy, rules file, credential, clearing of a credential or config (`apply-state`). It still takes its gateway's password, its key and its listen address, and, for a machine that lost its key, a new key with the removal of the store nobody can open.

- The doorway of the user's own computer tries its agent listener's address again when another program holds it.
