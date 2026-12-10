- The doorway is version 0.1.2: the version that carries latchkey 3.32.0 and detent 1.19.0, which `main` had moved to under the released number 0.1.1. Nothing is released by this change.

- The doorway's version is held to what was released. `released-inputs.json` records, for each released version (0.1.0 and 0.1.1 so far), a digest of everything its release build read, and the doorway's tests fail, with a sentence that says to raise `version`, while `package.json` names a recorded version and the checkout reads anything else. A version with no record is not released yet and may hold anything, so the first change after a release raises the version and later changes ride on it until the next release.

- `node scripts/print-released-inputs.mjs` prints the line that records a checkout as a release, which the release workflow prints for the promotion pull request to commit.
