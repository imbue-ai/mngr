import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

import { EncryptedStorage, EncryptedStorageError } from 'latchkey';

import {
  BROWSER_STATE_CHOICE_FILENAME,
  BROWSER_STATE_FILENAME,
  ensureRuntimeDirectory,
  removeFileIfPresent,
  writeFileAtomically,
} from '../machine/files.js';
import { isJsonArray, isJsonObject, memberOf, parseJson, type JsonObject, type JsonValue } from '../policy/json.js';
import { isBase64, requireKnownMembers, requireText } from './body.js';
import { OperationRefusal } from './refusal.js';
import type { Operation, OperationCall } from './route.js';
import type { OperationRuntime } from './runtime.js';
import { readSnapshot } from './snapshot.js';
import {
  BROWSER_STATE_HAND_OUT_LIMIT_BYTES,
  BROWSER_STATE_IMPORT_BODY_LIMIT_BYTES,
  BROWSER_STATE_TAKE_BACK_LIMIT_BYTES,
  type BrowserStateChoice,
  type BrowserStateExportAnswer,
  type BrowserStateImportAnswer,
} from './types.js';

/**
 * The browser a sign-in leaves on a machine, handed out to the next sign-in
 * and taken back from it, and the owner's choice about keeping one at all.
 * The design is section 4.6 of
 * specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md.
 *
 * A browser state is a set of live sessions, and it travels under a key made
 * for one sign-in. So nothing here logs what an operation was handed, and a
 * failure is told by its kind alone.
 */

const ENCRYPTION_KEY_BYTES = 32;
const MILLISECONDS_PER_SECOND = 1000;
/** What Playwright writes as the expiry of a cookie that lasts as long as its browser does. */
const SESSION_COOKIE_EXPIRY = -1;

/**
 * A browser state as Playwright keeps one: an object whose `cookies` and
 * `origins` are lists. Whatever else it holds is carried as it is.
 */
export interface BrowserState extends JsonObject {
  readonly cookies: readonly JsonValue[];
  readonly origins: readonly JsonValue[];
}

/** A state as it is handed out: its encrypted file, or null when nothing of it fits. */
export interface HandedOutState {
  readonly sealed: Buffer | null;
  readonly isTrimmed: boolean;
}

function requireEncryptionKey(body: JsonObject): string {
  const key = requireText(body, 'key');
  const bytes = Buffer.from(key, 'base64');
  if (bytes.length !== ENCRYPTION_KEY_BYTES || bytes.toString('base64') !== key) {
    throw new OperationRefusal('BAD_REQUEST', "The body's key must be a latchkey encryption key: 32 bytes as base64.");
  }
  return key;
}

/** The encrypted file a body carries, or null for a body that says the machine is to keep none. */
function readSealedState(body: JsonObject): Buffer | null {
  const encoded = memberOf(body, 'browser_state');
  if (encoded === null) {
    return null;
  }
  if (typeof encoded !== 'string' || encoded === '' || !isBase64(encoded)) {
    throw new OperationRefusal('BAD_REQUEST', "The body's browser_state must be base64, or null.");
  }
  const sealed = Buffer.from(encoded, 'base64');
  if (sealed.length > BROWSER_STATE_TAKE_BACK_LIMIT_BYTES) {
    throw new OperationRefusal(
      'BAD_REQUEST',
      `The browser state is larger than the ${String(BROWSER_STATE_TAKE_BACK_LIMIT_BYTES)} bytes a machine takes back.`
    );
  }
  return sealed;
}

function readChoice(latchkeyDirectory: string): BrowserStateChoice {
  const path = join(latchkeyDirectory, BROWSER_STATE_CHOICE_FILENAME);
  if (!existsSync(path)) {
    return 'UNSET';
  }
  const recorded = readFileSync(path, 'utf-8').trim();
  return recorded === 'KEEP' || recorded === 'DISCARD' ? recorded : 'UNSET';
}

function parseBrowserState(text: string): BrowserState | null {
  let parsed: JsonValue;
  try {
    parsed = parseJson(text);
  } catch (error) {
    if (error instanceof SyntaxError) {
      return null;
    }
    throw error;
  }
  if (!isJsonObject(parsed)) {
    return null;
  }
  const cookies = memberOf(parsed, 'cookies');
  const origins = memberOf(parsed, 'origins');
  return isJsonArray(cookies) && isJsonArray(origins) ? { ...parsed, cookies, origins } : null;
}

/** The state an encrypted file holds, or null for a file `key` does not open and for one that holds no browser state. */
function openBrowserState(key: string, path: string): BrowserState | null {
  let text: string | null;
  try {
    text = new EncryptedStorage(key).readFile(path);
  } catch (error) {
    if (error instanceof EncryptedStorageError) {
      return null;
    }
    throw error;
  }
  return text === null ? null : parseBrowserState(text);
}

/** Write a state under `key` as latchkey keeps one, without the indentation latchkey writes its own with. */
function writeBrowserState(key: string, path: string, state: BrowserState): void {
  new EncryptedStorage(key).writeFile(path, JSON.stringify(state));
}

/**
 * Run `use` over a directory of its own where nothing outlives a boot, and
 * remove the directory however `use` ends: what is written there is a
 * browser state under a key somebody else holds.
 */
function withScratchDirectory<T>(runtime: OperationRuntime, use: (directory: string) => T): T {
  const { scratchDirectory } = runtime.host;
  ensureRuntimeDirectory(scratchDirectory.path, scratchDirectory.isRamBackedRequired);
  const directory = mkdtempSync(join(scratchDirectory.path, 'browser-state.'));
  try {
    return use(directory);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
}

/**
 * Run a step that is handed a key and a state. Whatever fails in it may
 * quote either, so only its kind is told.
 */
function withoutTellingSecrets<T>(runtime: OperationRuntime, stepName: string, step: () => T): T {
  try {
    return step();
  } catch (error) {
    if (error instanceof OperationRefusal) {
      throw error;
    }
    const kind = error instanceof Error ? error.name : 'an unknown failure';
    runtime.host.logger.error(`${stepName} failed: ${kind}`);
    throw new OperationRefusal('INTERNAL_ERROR', `${stepName} failed.`);
  }
}

function isExpiredCookie(cookie: JsonValue, nowSeconds: number): boolean {
  if (!isJsonObject(cookie)) {
    return false;
  }
  const expires = memberOf(cookie, 'expires');
  return typeof expires === 'number' && expires !== SESSION_COOKIE_EXPIRY && expires <= nowSeconds;
}

/**
 * Seal a state for handing out, with `seal`, so that its encrypted file is
 * at most `limitBytes`. A state that is larger is trimmed in a fixed order,
 * and no further than it takes:
 *
 * 1. The cookies whose expiry has passed are dropped.
 * 2. What one origin stored is dropped, one origin at a time, the largest
 *    first. An origin is in a state for what it stored alone, so its whole
 *    entry goes.
 * 3. A state whose cookies alone do not fit is not handed out at all.
 *
 * Dropping more never makes the file larger, so the fewest origins to drop
 * are found by halving, which seals a state a few times where trying each
 * count in turn would seal it once for every origin.
 */
export function sealWithinLimit(
  state: BrowserState,
  limitBytes: number,
  nowSeconds: number,
  seal: (trimmed: BrowserState) => Buffer
): HandedOutState {
  const whole = seal(state);
  if (whole.length <= limitBytes) {
    return { sealed: whole, isTrimmed: false };
  }

  const unexpired: BrowserState = {
    ...state,
    cookies: state.cookies.filter((cookie) => !isExpiredCookie(cookie, nowSeconds)),
  };
  if (unexpired.cookies.length < state.cookies.length) {
    const sealed = seal(unexpired);
    if (sealed.length <= limitBytes) {
      return { sealed, isTrimmed: true };
    }
  }

  const { origins } = unexpired;
  if (origins.length === 0) {
    return { sealed: null, isTrimmed: true };
  }
  const largestFirst = origins
    .map((origin, index) => ({ index, sizeBytes: Buffer.byteLength(JSON.stringify(origin), 'utf-8') }))
    .sort((left, right) => right.sizeBytes - left.sizeBytes || left.index - right.index)
    .map((entry) => entry.index);
  const sealWithout = (droppedCount: number): Buffer => {
    const dropped = new Set(largestFirst.slice(0, droppedCount));
    return seal({ ...unexpired, origins: origins.filter((_origin, index) => !dropped.has(index)) });
  };
  let sealed = sealWithout(origins.length);
  if (sealed.length > limitBytes) {
    return { sealed: null, isTrimmed: true };
  }
  let fewest = 1;
  let most = origins.length - 1;
  while (fewest <= most) {
    const droppedCount = Math.floor((fewest + most) / 2);
    const candidate = sealWithout(droppedCount);
    if (candidate.length <= limitBytes) {
      sealed = candidate;
      most = droppedCount - 1;
    } else {
      fewest = droppedCount + 1;
    }
  }
  return { sealed, isTrimmed: true };
}

/**
 * The browser state the machine holds, or null when it holds none it can
 * hand out: no file, no key, or a file its key does not open. With either
 * of the last two the next sign-in starts from an empty browser, which the
 * log says.
 */
function readMachineState(runtime: OperationRuntime): BrowserState | null {
  const { host } = runtime;
  const path = join(host.latchkeyDirectory, BROWSER_STATE_FILENAME);
  if (!existsSync(path)) {
    return null;
  }
  const machineKey = host.readEncryptionKey();
  const state =
    machineKey === null
      ? null
      : withoutTellingSecrets(runtime, "Reading the machine's browser state", () => openBrowserState(machineKey, path));
  if (state === null) {
    host.logger.warning('The machine holds a browser state it cannot open, so none is handed out.');
  }
  return state;
}

/**
 * Hand the machine's browser state out under a key made for one sign-in. A
 * machine hands one out only when its owner chose to keep one, and it
 * changes nothing here.
 */
async function exportState(runtime: OperationRuntime, call: OperationCall): Promise<BrowserStateExportAnswer> {
  requireKnownMembers(call.body, ['key']);
  const key = requireEncryptionKey(call.body);
  const choice = readChoice(runtime.host.latchkeyDirectory);
  const state = choice === 'KEEP' ? readMachineState(runtime) : null;
  if (state === null) {
    return { choice, browser_state: null, is_trimmed: false };
  }
  const nowSeconds = Date.now() / MILLISECONDS_PER_SECOND;
  const handedOut = withoutTellingSecrets(runtime, "Handing out the machine's browser state", () =>
    withScratchDirectory(runtime, (directory) =>
      sealWithinLimit(state, BROWSER_STATE_HAND_OUT_LIMIT_BYTES, nowSeconds, (trimmed) => {
        const path = join(directory, BROWSER_STATE_FILENAME);
        writeBrowserState(key, path, trimmed);
        return readFileSync(path);
      })
    )
  );
  return {
    choice,
    browser_state: handedOut.sealed === null ? null : handedOut.sealed.toString('base64'),
    is_trimmed: handedOut.isTrimmed,
  };
}

/**
 * Take a browser state back in place of the one the machine had, or have the
 * machine keep none, and record which the owner chose. A state is opened and
 * checked before anything is changed, so one that is refused leaves the
 * machine as it was.
 */
async function importState(runtime: OperationRuntime, call: OperationCall): Promise<BrowserStateImportAnswer> {
  requireKnownMembers(call.body, ['key', 'browser_state']);
  const key = requireEncryptionKey(call.body);
  const sealed = readSealedState(call.body);
  const { host } = runtime;
  // The answer holds the snapshot, so a doorway that could not read one refuses before it changes anything.
  runtime.store.environment();
  const machineKey = host.readEncryptionKey();
  if (machineKey === null) {
    throw new OperationRefusal('STORE_UNAVAILABLE', 'The machine holds no key for its credential store.');
  }
  const statePath = join(host.latchkeyDirectory, BROWSER_STATE_FILENAME);
  const choicePath = join(host.latchkeyDirectory, BROWSER_STATE_CHOICE_FILENAME);

  if (sealed === null) {
    removeFileIfPresent(statePath);
    writeFileAtomically(choicePath, 'DISCARD\n');
    return { snapshot: await readSnapshot(runtime, call.policy), choice: 'DISCARD' };
  }
  const state = withoutTellingSecrets(runtime, 'Opening a browser state', () =>
    withScratchDirectory(runtime, (directory) => {
      const path = join(directory, BROWSER_STATE_FILENAME);
      writeFileSync(path, sealed, { mode: 0o600 });
      return openBrowserState(key, path);
    })
  );
  if (state === null) {
    throw new OperationRefusal(
      'BROWSER_STATE_UNREADABLE',
      'The browser state is not one the key opens, or it does not hold the cookies and the origins of a browser.'
    );
  }
  withoutTellingSecrets(runtime, "Writing the machine's browser state", () => {
    writeBrowserState(machineKey, statePath, state);
  });
  writeFileAtomically(choicePath, 'KEEP\n');
  return { snapshot: await readSnapshot(runtime, call.policy), choice: 'KEEP' };
}

export function browserStateOperations(runtime: OperationRuntime): readonly Operation[] {
  return [
    {
      name: 'browser-state.export',
      method: 'POST',
      turn: 'NONE',
      handle: (call) => exportState(runtime, call),
    },
    {
      name: 'browser-state.import',
      method: 'POST',
      turn: 'WHOLE',
      bodyLimitBytes: BROWSER_STATE_IMPORT_BODY_LIMIT_BYTES,
      handle: (call) => importState(runtime, call),
    },
  ];
}
