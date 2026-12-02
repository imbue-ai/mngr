import { readdirSync } from 'node:fs';
import { join } from 'node:path';

/**
 * Every file under a directory, as paths relative to it with forward slashes,
 * sorted. Anything that is neither a file nor a directory (a symbolic link,
 * say) is refused and not left out: an archive can hold nothing else, and a
 * digest of the files would say nothing of it.
 */
export function listFiles(directory) {
  const found = [];
  const walk = (current, prefix) => {
    for (const entry of readdirSync(current, { withFileTypes: true })) {
      const path = join(current, entry.name);
      if (entry.isDirectory()) {
        walk(path, `${prefix}${entry.name}/`);
      } else if (entry.isFile()) {
        found.push(`${prefix}${entry.name}`);
      } else {
        throw new Error(`${path} is neither a file nor a directory.`);
      }
    }
  };
  walk(directory, '');
  return found.sort();
}
