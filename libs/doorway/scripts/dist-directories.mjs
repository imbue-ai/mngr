// Where a build is written, and where the built doorway is run from.
//
// A build writes to the staged directory and is moved into place whole once
// it is complete: the doorway is run out of `dist/` by whatever started it
// from this checkout, so `dist/` is never without a build while one is made.
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

export const PROJECT_DIRECTORY = join(dirname(fileURLToPath(import.meta.url)), '..');
export const DIST_DIRECTORY = join(PROJECT_DIRECTORY, 'dist');
/** Named as the `outDir` of tsconfig.build.json. */
export const STAGED_DIST_DIRECTORY = join(PROJECT_DIRECTORY, 'dist.next');
export const PREVIOUS_DIST_DIRECTORY = join(PROJECT_DIRECTORY, 'dist.previous');
