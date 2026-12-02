An integration branch for testing the web-only arc by hand. It combines `mngr/web-only-phase-9`, `mngr/web-only-phase-10`, `mngr/web-only-phase-11`, `mngr/master-password` and `mngr/web-backups-and-passwords`, and is not meant to merge as it is: each of those branches lands by its own pull request. What changes in this project is what the entries of phases 9, 10 and 11 in this directory describe, and where the branches meet:

- A machine's doorway serves the two `browser-state` operations of phase 11 beside the three `update` operations of phase 10, and its signed listener carries both groups. The doorway of the user's own computer serves neither.

- The signed listener holds the answer key it read before an operation across the operation, as phase 9 has it, on the path phase 11 gave a request with a large body.

- `pnpm run build` writes the build beside `dist/` and moves it into place whole, where it deleted `dist/` first: a doorway started from the checkout while a build ran found no program.

- `node scripts/build-package.mjs` builds the doorway and its package and records a digest of what they read (`dist-package/inputs.sha256`). With `--if-stale` it builds nothing while that digest is still the checkout's. `pnpm run package` on its own removes the digest, so the build after it is never skipped.
