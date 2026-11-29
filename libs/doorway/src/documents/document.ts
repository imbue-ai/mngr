import { DocumentError } from '../errors.js';

/**
 * A document is what a desktop hands a machine: one `<key> <base64>` line for
 * each entry. An answer is what the machine hands back: one
 * `MNGR_LATCHKEY_<NAME>=<base64>` line for each thing it was asked, any line
 * of explanation, and a last line that names the outcome.
 *
 * CLEANUP: the documents, and every module of this directory, go when the
 * desktop's own code stops sending them (phase 14 of
 * specs/web-desktop-consolidation), which is when the operations that replace
 * them are named by every supported machine.
 */

export const ANSWER_PREFIX = 'MNGR_LATCHKEY_';
export const OUTCOME_DONE = 'MNGR_LATCHKEY_OUTCOME=DONE';
export const OUTCOME_FAILED = 'MNGR_LATCHKEY_OUTCOME=FAILED';
export const OUTCOME_POLICY_CHANGED = 'MNGR_LATCHKEY_OUTCOME=POLICY_CHANGED';

const ENTRY_KEY_PATTERN = /^[a-z_]+$/;
const BASE64_CHARACTERS_PATTERN = /^[A-Za-z0-9+/]*={0,2}$/;

export type Document = ReadonlyMap<string, Buffer>;

/** The answer of an update made from another policy than the machine holds, none of which was applied. */
export interface PolicyChanged {
  readonly isPolicyChanged: true;
}

/**
 * What a handler leaves to be done once its turn is over, which answers in
 * its place: the lines of the answer, or the error a handler would throw.
 * Whatever may wait for another turn goes here, where it holds none.
 */
export interface AfterTurn {
  readonly afterTurn: () => Promise<readonly string[]>;
}

/**
 * What a document's handler answers: the lines of its answer, that the
 * document was made from another policy, or what is left once its turn is
 * over.
 */
export type HandlerResult = readonly string[] | PolicyChanged | AfterTurn;

/**
 * Whether a value is padded base64. Checked without a repeated group, which
 * runs out of stack on an entry of a few megabytes.
 */
function isBase64(encoded: string): boolean {
  return encoded.length % 4 === 0 && BASE64_CHARACTERS_PATTERN.test(encoded);
}

export function parseDocument(text: string): Document {
  const entries = new Map<string, Buffer>();
  for (const line of text.split('\n')) {
    const trimmed = line.trim();
    if (trimmed === '') {
      continue;
    }
    const separatorIndex = trimmed.indexOf(' ');
    const key = separatorIndex === -1 ? trimmed : trimmed.slice(0, separatorIndex);
    const encoded = separatorIndex === -1 ? '' : trimmed.slice(separatorIndex + 1).trim();
    if (!ENTRY_KEY_PATTERN.test(key)) {
      throw new DocumentError(`malformed document entry: ${key}`);
    }
    if (!isBase64(encoded)) {
      throw new DocumentError(`the document's ${key} entry is not the base64 it should be`);
    }
    entries.set(key, Buffer.from(encoded, 'base64'));
  }
  return entries;
}

/** Refuse a document that carries an entry this build of the doorway does not apply. */
export function requireKnownEntries(document: Document, knownEntries: ReadonlySet<string>, documentName: string): void {
  for (const key of document.keys()) {
    if (!knownEntries.has(key)) {
      throw new DocumentError(`this machine's doorway does not know the ${key} entry of ${documentName}`);
    }
  }
}

export function requireEntry(document: Document, key: string): Buffer {
  const value = document.get(key);
  if (value === undefined) {
    throw new DocumentError(`the document lacks its ${key} entry`);
  }
  return value;
}

export function requireTextEntry(document: Document, key: string): string {
  return requireEntry(document, key).toString('utf-8');
}

export function formatAnswer(name: string, value: Buffer | string): string {
  const bytes = typeof value === 'string' ? Buffer.from(value, 'utf-8') : value;
  return `${ANSWER_PREFIX}${name}=${bytes.toString('base64')}`;
}

export function formatFlagAnswer(name: string, isSet: boolean): string {
  return formatAnswer(name, isSet ? '1' : '0');
}

/** The body of an answer that ran to its end: its lines, and the outcome last. */
export function completedAnswer(lines: readonly string[]): string {
  return [...lines, OUTCOME_DONE].join('\n') + '\n';
}

/** The body of the answer to an update that was made from another policy than the machine holds. */
export function policyChangedAnswer(): string {
  return `${OUTCOME_POLICY_CHANGED}\n`;
}

/** The body of an answer that did not: one line that says why, and the outcome last. */
export function failedAnswer(reason: string): string {
  const reasonOnOneLine = reason.replace(/\s*\n\s*/g, ' ').trim();
  return `Error: ${reasonOnOneLine}\n${OUTCOME_FAILED}\n`;
}
