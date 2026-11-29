// tsc leaves the output of a source file that was deleted or renamed, and the
// machine's package is built from everything dist/ holds: start each build
// from nothing.
import { rmSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

rmSync(join(dirname(fileURLToPath(import.meta.url)), '..', 'dist'), { recursive: true, force: true });
