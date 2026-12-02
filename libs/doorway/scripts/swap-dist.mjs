// Put the staged build in place of the one before it. Each of the two moves
// is one rename, so `dist/` is missing for no longer than it takes to make
// the second.
import { existsSync, renameSync, rmSync } from 'node:fs';

import { DIST_DIRECTORY, PREVIOUS_DIST_DIRECTORY, STAGED_DIST_DIRECTORY } from './dist-directories.mjs';

if (existsSync(DIST_DIRECTORY)) {
  renameSync(DIST_DIRECTORY, PREVIOUS_DIST_DIRECTORY);
}
renameSync(STAGED_DIST_DIRECTORY, DIST_DIRECTORY);
rmSync(PREVIOUS_DIST_DIRECTORY, { recursive: true, force: true });
