// tsc emits nothing for what is not TypeScript: the extension files, which
// are JavaScript already, and the data files the catalog is read from. Copy
// each beside the modules that load it.
import { cpSync, mkdirSync, readdirSync } from 'node:fs';
import { join } from 'node:path';

import { PROJECT_DIRECTORY, STAGED_DIST_DIRECTORY } from './dist-directories.mjs';

const copies = [
  { directory: 'extensions', suffix: '.mjs' },
  { directory: 'data', suffix: '.json' },
];

for (const { directory, suffix } of copies) {
  const sourceDirectory = join(PROJECT_DIRECTORY, 'src', directory);
  const destinationDirectory = join(STAGED_DIST_DIRECTORY, directory);
  mkdirSync(destinationDirectory, { recursive: true });
  for (const name of readdirSync(sourceDirectory)) {
    if (name.endsWith(suffix)) {
      cpSync(join(sourceDirectory, name), join(destinationDirectory, name));
    }
  }
}
