import { existsSync, mkdirSync } from 'node:fs';
import { dirname } from 'node:path';

import { describeError } from '../errors.js';
import type { Logger } from '../logging.js';
import { writeFileAtomically } from '../machine/files.js';
import { generatePrivateKeyText } from './sshKeys.js';

/**
 * Make the key a doorway signs its answers with, on its first start, in a
 * file only its user reads. A file that is there is never written over,
 * whatever it holds: the record of every workspace with web access that this
 * doorway serves names the key in it.
 */
export function ensureAnswerKey(answerKeyPath: string, logger: Logger): void {
  if (existsSync(answerKeyPath)) {
    return;
  }
  try {
    mkdirSync(dirname(answerKeyPath), { recursive: true, mode: 0o700 });
    writeFileAtomically(answerKeyPath, generatePrivateKeyText());
  } catch (error) {
    // The doorway serves its agents and its owner all the same, and its status says what the signed listener lacks.
    logger.error(`The key answers are signed with could not be created at ${answerKeyPath}: ${describeError(error)}`);
    return;
  }
  logger.info(`Created the key answers are signed with at ${answerKeyPath}`);
}
