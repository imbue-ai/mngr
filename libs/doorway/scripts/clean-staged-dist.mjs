// tsc leaves the output of a source file that was deleted or renamed, and the
// machine's package is built from everything the build holds: start each
// build from nothing, in the directory it is staged in.
import { rmSync } from 'node:fs';

import { PREVIOUS_DIST_DIRECTORY, STAGED_DIST_DIRECTORY } from './dist-directories.mjs';

rmSync(STAGED_DIST_DIRECTORY, { recursive: true, force: true });
// What a swap that did not finish left behind.
rmSync(PREVIOUS_DIST_DIRECTORY, { recursive: true, force: true });
