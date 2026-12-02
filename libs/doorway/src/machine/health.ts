import { mkdirSync } from 'node:fs';
import { dirname } from 'node:path';

import type { AgentListenerStatus } from '../status.js';
import { removeFileIfPresent, writeFileAtomically } from './files.js';

/**
 * The health line: one line a machine's doorway writes about itself, which
 * the updater reads to learn that the doorway an update installed came up,
 * with nothing to parse and no request to send. It is the package's version,
 * `SERVING` or `NOT_SERVING` for the agent listener, and the reason it is not
 * serving or `-`.
 *
 * The line is published whole, so the updater never reads half of one.
 */
export function writeHealthLine(path: string, packageVersion: string, agentListener: AgentListenerStatus): void {
  mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
  writeFileAtomically(path, `${packageVersion} ${agentListener.state} ${agentListener.reason ?? '-'}\n`);
}

/** A doorway that has stopped says nothing of itself. */
export function removeHealthLine(path: string): void {
  removeFileIfPresent(path);
}
