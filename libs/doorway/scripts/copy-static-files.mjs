// tsc emits nothing for what is not TypeScript: the extension files, which
// are JavaScript already, and the data files the catalog is read from. Copy
// each beside the modules that load it.
import { cpSync, mkdirSync, readdirSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const projectDirectory = join(dirname(fileURLToPath(import.meta.url)), '..');
const copies = [
  { directory: 'extensions', suffix: '.mjs' },
  { directory: 'data', suffix: '.json' },
];

for (const { directory, suffix } of copies) {
  const sourceDirectory = join(projectDirectory, 'src', directory);
  const destinationDirectory = join(projectDirectory, 'dist', directory);
  mkdirSync(destinationDirectory, { recursive: true });
  for (const name of readdirSync(sourceDirectory)) {
    if (name.endsWith(suffix)) {
      cpSync(join(sourceDirectory, name), join(destinationDirectory, name));
    }
  }
}
