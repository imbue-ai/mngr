import { existsSync, readdirSync, readFileSync, statSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

import { EncryptedStorage, generateKey } from 'latchkey';
import { describe, expect, it } from 'vitest';

import { BROWSER_STATE_CHOICE_FILENAME, BROWSER_STATE_FILENAME } from '../src/machine/files.js';
import { sealWithinLimit, type BrowserState } from '../src/operations/browserState.js';
import type { OperationHost } from '../src/operations/host.js';
import {
  BROWSER_STATE_HAND_OUT_LIMIT_BYTES,
  BROWSER_STATE_IMPORT_BODY_LIMIT_BYTES,
  BROWSER_STATE_TAKE_BACK_LIMIT_BYTES,
  OPERATION_BODY_LIMIT_BYTES,
  type BrowserStateExportAnswer,
} from '../src/operations/types.js';
import type { JsonObject } from '../src/policy/json.js';
import type { DoorwayStatus } from '../src/status.js';
import {
  createRecordingLogger,
  makeMachineLayout,
  makeOperationHost,
  openUnderKey,
  sealUnderKey,
  sendOperation,
  serveOperations,
  startMachine,
  type RecordingLogger,
  type SendOperation,
} from './support.js';

/**
 * A machine's browser state: how one is trimmed for handing out, and what
 * the two operations do at the sizes a sign-in really has. The cases of
 * `tests/vectors/operations/browser_state.json` hold what they answer for
 * each choice and each state a case can spell out.
 */

const NOW_SECONDS = 1_800_000_000;
const KIBIBYTE = 1024;
const MEBIBYTE = 1024 * KIBIBYTE;

function cookie(name: string, expires: number | undefined, valueBytes = 16): JsonObject {
  return {
    name,
    value: 'v'.repeat(valueBytes),
    domain: '.example.com',
    path: '/',
    ...(expires === undefined ? {} : { expires }),
  };
}

/** One origin of a state, with `storedBytes` of local storage. */
function origin(name: string, storedBytes: number): JsonObject {
  return { origin: `https://${name}.example.com`, localStorage: [{ name: 'kept', value: 's'.repeat(storedBytes) }] };
}

function namesOf(entries: readonly unknown[], member: 'name' | 'origin'): readonly string[] {
  return entries.map((entry) => String((entry as Readonly<Record<string, unknown>>)[member]));
}

/** A state as its own bytes, which is all the order of trimming depends on. */
function plainly(state: BrowserState): Buffer {
  return Buffer.from(JSON.stringify(state), 'utf-8');
}

function sizeOf(state: BrowserState): number {
  return plainly(state).length;
}

describe('trimming a browser state for handing out', () => {
  it('hands a state that fits out whole, with the cookies whose expiry has passed', () => {
    const state: BrowserState = {
      cookies: [cookie('lasting', NOW_SECONDS + 60), cookie('expired', NOW_SECONDS - 60)],
      origins: [origin('app', 100)],
    };

    const handedOut = sealWithinLimit(state, sizeOf(state), NOW_SECONDS, plainly);

    expect(handedOut.isTrimmed).toBe(false);
    expect(JSON.parse(handedOut.sealed?.toString('utf-8') ?? '')).toEqual(state);
  });

  it('drops the cookies whose expiry has passed, and nothing else, when the rest then fits', () => {
    const state: BrowserState = {
      cookies: [
        cookie('lasting', NOW_SECONDS + 1),
        cookie('expired', NOW_SECONDS - 1, 500),
        cookie('of-the-session', -1),
        cookie('expiring-now', NOW_SECONDS, 500),
        cookie('with-no-expiry', undefined),
      ],
      origins: [origin('app', 100)],
    };

    const handedOut = sealWithinLimit(state, sizeOf(state) - 1, NOW_SECONDS, plainly);

    const kept = JSON.parse(handedOut.sealed?.toString('utf-8') ?? '') as BrowserState;
    expect(handedOut.isTrimmed).toBe(true);
    expect(namesOf(kept.cookies, 'name')).toEqual(['lasting', 'of-the-session', 'with-no-expiry']);
    expect(kept.origins).toEqual(state.origins);
  });

  it('drops what the largest origin stored first, and no more origins than it takes', () => {
    const state: BrowserState = {
      cookies: [cookie('lasting', NOW_SECONDS + 60)],
      origins: [origin('small', 100), origin('largest', 5000), origin('medium', 2000), origin('large', 3000)],
    };
    const withoutLargest = sizeOf({ ...state, origins: state.origins.filter((_origin, index) => index !== 1) });

    const oneDropped = sealWithinLimit(state, withoutLargest, NOW_SECONDS, plainly);
    const twoDropped = sealWithinLimit(state, withoutLargest - 1, NOW_SECONDS, plainly);

    const afterOne = JSON.parse(oneDropped.sealed?.toString('utf-8') ?? '') as BrowserState;
    const afterTwo = JSON.parse(twoDropped.sealed?.toString('utf-8') ?? '') as BrowserState;
    expect(oneDropped.isTrimmed).toBe(true);
    expect(namesOf(afterOne.origins, 'origin')).toEqual([
      'https://small.example.com',
      'https://medium.example.com',
      'https://large.example.com',
    ]);
    expect(namesOf(afterTwo.origins, 'origin')).toEqual(['https://small.example.com', 'https://medium.example.com']);
    expect(afterTwo.cookies).toEqual(state.cookies);
  });

  it('keeps the cookies alone when nothing an origin stored fits beside them', () => {
    const state: BrowserState = {
      cookies: [cookie('lasting', NOW_SECONDS + 60)],
      origins: [origin('one', 300), origin('other', 300)],
    };
    const cookiesAlone: BrowserState = { ...state, origins: [] };

    const handedOut = sealWithinLimit(state, sizeOf(cookiesAlone), NOW_SECONDS, plainly);

    expect(handedOut.isTrimmed).toBe(true);
    expect(JSON.parse(handedOut.sealed?.toString('utf-8') ?? '')).toEqual(cookiesAlone);
  });

  it.each([
    ['with origins', [origin('one', 300)]],
    ['with none', []],
  ])('hands nothing out of a state %s whose cookies alone do not fit', (_name, origins) => {
    const state: BrowserState = { cookies: [cookie('lasting', NOW_SECONDS + 60, 2000)], origins };

    const handedOut = sealWithinLimit(state, sizeOf({ ...state, origins: [] }) - 1, NOW_SECONDS, plainly);

    expect(handedOut).toEqual({ sealed: null, isTrimmed: true });
  });

  it('finds the fewest origins to drop among a thousand without sealing the state for each', () => {
    const origins = Array.from({ length: 1000 }, (_unused, index) => origin(`site-${String(index)}`, 100 + index));
    const state: BrowserState = { cookies: [cookie('lasting', NOW_SECONDS + 60)], origins };
    const limitBytes = Math.floor(sizeOf(state) / 3);
    let sealCount = 0;

    const handedOut = sealWithinLimit(state, limitBytes, NOW_SECONDS, (trimmed) => {
      sealCount += 1;
      return plainly(trimmed);
    });

    const kept = JSON.parse(handedOut.sealed?.toString('utf-8') ?? '') as BrowserState;
    // The origins are in order of size, so the ones kept are the first of them, and one more would not fit.
    expect(kept.origins).toEqual(origins.slice(0, kept.origins.length));
    expect(sizeOf(kept)).toBeLessThanOrEqual(limitBytes);
    expect(sizeOf({ ...state, origins: origins.slice(0, kept.origins.length + 1) })).toBeGreaterThan(limitBytes);
    expect(sealCount).toBeLessThan(15);
  });
});

interface OperatedMachine {
  readonly host: OperationHost;
  readonly logger: RecordingLogger;
  readonly machineKey: string;
  readonly statePath: string;
  readonly choicePath: string;
  readonly operate: SendOperation;
  /** Give the machine a state under its own key, and its owner's choice to keep one. */
  hold(state: BrowserState): void;
  /** The state the machine holds, as its own key opens it, or null for none. */
  held(): unknown;
}

/** The operations of a machine's doorway over a latchkey directory of the test's own. */
async function operateMachine(): Promise<OperatedMachine> {
  const logger = createRecordingLogger();
  const host = makeOperationHost({ isBrowserStateServed: true, logger });
  const machineKey = host.readEncryptionKey() ?? '';
  const statePath = join(host.latchkeyDirectory, BROWSER_STATE_FILENAME);
  const choicePath = join(host.latchkeyDirectory, BROWSER_STATE_CHOICE_FILENAME);
  return {
    host,
    logger,
    machineKey,
    statePath,
    choicePath,
    operate: await serveOperations(host),
    hold: (state) => {
      new EncryptedStorage(machineKey).writeFile(statePath, JSON.stringify(state));
      writeFileSync(choicePath, 'KEEP\n');
    },
    held: () => JSON.parse(new EncryptedStorage(machineKey).readFile(statePath) ?? 'null') as unknown,
  };
}

/** The state an encrypted file holds under `key`. */
function openUnder(key: string, sealed: string): BrowserState {
  return JSON.parse(openUnderKey(key, sealed)) as BrowserState;
}

function sealedBytesOf(sealed: string): number {
  return Buffer.from(sealed, 'base64').length;
}

describe('handing out the browser state of a machine', () => {
  it('leaves behind what the largest origin stored when the state is over the size a sign-in is given', async () => {
    const machine = await operateMachine();
    const key = generateKey();
    const state: BrowserState = {
      cookies: [cookie('lasting', NOW_SECONDS + 60)],
      origins: [origin('middle', 600 * KIBIBYTE), origin('largest', 900 * KIBIBYTE), origin('small', 300 * KIBIBYTE)],
    };
    machine.hold(state);

    const answer = (await machine.operate('browser-state/export', { key })).body as BrowserStateExportAnswer;

    const handedOut = openUnder(key, answer.browser_state ?? '');
    expect(answer).toMatchObject({ choice: 'KEEP', is_trimmed: true });
    expect(sealedBytesOf(sealUnderKey(key, JSON.stringify(state)))).toBeGreaterThan(BROWSER_STATE_HAND_OUT_LIMIT_BYTES);
    expect(sealedBytesOf(answer.browser_state ?? '')).toBeLessThanOrEqual(BROWSER_STATE_HAND_OUT_LIMIT_BYTES);
    expect(namesOf(handedOut.origins, 'origin')).toEqual(['https://middle.example.com', 'https://small.example.com']);
    expect(handedOut.cookies).toEqual(state.cookies);
    // The machine's own state is as it was.
    expect(machine.held()).toEqual(state);
  });

  it('leaves behind the cookies whose expiry has passed when that is all it takes', async () => {
    const machine = await operateMachine();
    const key = generateKey();
    const longAgo = Math.floor(Date.now() / 1000) - 3600;
    const state: BrowserState = {
      cookies: [cookie('expired', longAgo, MEBIBYTE), cookie('of-the-session', -1, 100 * KIBIBYTE)],
      origins: [origin('app', 700 * KIBIBYTE)],
    };
    machine.hold(state);

    const answer = (await machine.operate('browser-state/export', { key })).body as BrowserStateExportAnswer;

    const handedOut = openUnder(key, answer.browser_state ?? '');
    expect(answer.is_trimmed).toBe(true);
    expect(namesOf(handedOut.cookies, 'name')).toEqual(['of-the-session']);
    expect(handedOut.origins).toEqual(state.origins);
  });

  it('hands out none of a state whose cookies alone are over the size, and says it was trimmed', async () => {
    const machine = await operateMachine();
    machine.hold({ cookies: [cookie('of-the-session', -1, 1700 * KIBIBYTE)], origins: [origin('app', 100)] });

    const answer = await machine.operate('browser-state/export', { key: generateKey() });

    expect(answer).toEqual({ status: 200, body: { choice: 'KEEP', browser_state: null, is_trimmed: true } });
  });

  it('hands out none, and says so in its log, of a state the machine’s key does not open', async () => {
    const machine = await operateMachine();
    new EncryptedStorage(generateKey()).writeFile(machine.statePath, JSON.stringify({ cookies: [], origins: [] }));
    writeFileSync(machine.choicePath, 'KEEP\n');

    const answer = await machine.operate('browser-state/export', { key: generateKey() });

    expect(answer).toEqual({ status: 200, body: { choice: 'KEEP', browser_state: null, is_trimmed: false } });
    expect(machine.logger.lines).toContain(
      'WARNING The machine holds a browser state it cannot open, so none is handed out.'
    );
  });

  it('reads a choice that is neither word as a machine nobody asked', async () => {
    const machine = await operateMachine();
    machine.hold({ cookies: [], origins: [] });
    writeFileSync(machine.choicePath, 'MAYBE\n');

    const answer = await machine.operate('browser-state/export', { key: generateKey() });

    expect(answer.body).toEqual({ choice: 'UNSET', browser_state: null, is_trimmed: false });
  });
});

describe('taking the browser state of a machine back', () => {
  const STATE: BrowserState = {
    cookies: [cookie('lasting', NOW_SECONDS + 60)],
    origins: [origin('app', 100)],
  };

  it('keeps it in a file only its owner reads, and leaves nothing where it was opened', async () => {
    const machine = await operateMachine();
    const key = generateKey();

    const taken = await machine.operate('browser-state/import', {
      key,
      browser_state: sealUnderKey(key, JSON.stringify(STATE, null, 2)),
    });
    await machine.operate('browser-state/export', { key });

    expect(taken).toMatchObject({ status: 200, body: { choice: 'KEEP' } });
    expect(machine.held()).toEqual(STATE);
    expect(statSync(machine.statePath).mode & 0o777).toBe(0o600);
    expect(statSync(machine.choicePath).mode & 0o777).toBe(0o600);
    expect(readFileSync(machine.choicePath, 'utf-8')).toBe('KEEP\n');
    expect(readdirSync(machine.host.latchkeyDirectory).filter((name) => name.includes('.tmp'))).toEqual([]);
    expect(readdirSync(machine.host.scratchDirectory.path)).toEqual([]);
  });

  it('answers the same and leaves the same state when it is delivered twice', async () => {
    const machine = await operateMachine();
    const key = generateKey();
    const body = { key, browser_state: sealUnderKey(key, JSON.stringify(STATE)) };

    const first = await machine.operate('browser-state/import', body);
    const again = await machine.operate('browser-state/import', body);

    expect(first.status).toBe(200);
    expect(again).toEqual(first);
    expect(machine.held()).toEqual(STATE);
  });

  it('takes one of the size a machine takes back, in a body larger than any other operation takes', async () => {
    const machine = await operateMachine();
    const key = generateKey();
    const state: BrowserState = { cookies: [], origins: [origin('app', 2900 * KIBIBYTE)] };
    const sealed = sealUnderKey(key, JSON.stringify(state));

    const taken = await machine.operate('browser-state/import', { key, browser_state: sealed });

    expect(sealedBytesOf(sealed)).toBeGreaterThan(BROWSER_STATE_HAND_OUT_LIMIT_BYTES);
    expect(sealedBytesOf(sealed)).toBeLessThanOrEqual(BROWSER_STATE_TAKE_BACK_LIMIT_BYTES);
    expect(sealed.length).toBeGreaterThan(OPERATION_BODY_LIMIT_BYTES);
    expect(taken).toMatchObject({ status: 200, body: { choice: 'KEEP' } });
    expect(machine.held()).toEqual(state);
  });

  it('refuses one over the size a machine takes back, and keeps what it had', async () => {
    const machine = await operateMachine();
    machine.hold(STATE);
    const key = generateKey();
    const sealed = sealUnderKey(key, JSON.stringify({ cookies: [], origins: [origin('app', 3200 * KIBIBYTE)] }));

    const refused = await machine.operate('browser-state/import', { key, browser_state: sealed });

    expect(sealedBytesOf(sealed)).toBeGreaterThan(BROWSER_STATE_TAKE_BACK_LIMIT_BYTES);
    expect(Buffer.byteLength(JSON.stringify({ key, browser_state: sealed }))).toBeLessThan(
      BROWSER_STATE_IMPORT_BODY_LIMIT_BYTES
    );
    expect(refused).toMatchObject({ status: 400, body: { code: 'BAD_REQUEST' } });
    expect(machine.held()).toEqual(STATE);
  });

  it('refuses a body over the size it reads, and keeps what it had', async () => {
    const machine = await operateMachine();
    machine.hold(STATE);

    const refused = await machine.operate('browser-state/import', {
      key: generateKey(),
      browser_state: 'A'.repeat(BROWSER_STATE_IMPORT_BODY_LIMIT_BYTES),
    });

    expect(refused).toMatchObject({ status: 400, body: { code: 'BAD_REQUEST' } });
    // The state inside is over the size a machine takes back too, which is refused with the same code.
    expect((refused.body as { error: string }).error).toContain(String(BROWSER_STATE_IMPORT_BODY_LIMIT_BYTES));
    expect(machine.held()).toEqual(STATE);
  });

  it('holds the operation that hands a state out to the size every other operation takes', async () => {
    const machine = await operateMachine();

    const refused = await machine.operate('browser-state/export', {
      key: generateKey(),
      more: 'A'.repeat(OPERATION_BODY_LIMIT_BYTES),
    });

    expect(refused).toMatchObject({ status: 400, body: { code: 'BAD_REQUEST' } });
    expect((refused.body as { error: string }).error).toContain(String(OPERATION_BODY_LIMIT_BYTES));
  });

  it('refuses a state on a machine whose credential store its key does not open, before it changes anything', async () => {
    const machine = await operateMachine();
    writeFileSync(join(machine.host.latchkeyDirectory, 'credentials.json.enc'), 'not a store');
    const key = generateKey();

    const refused = await machine.operate('browser-state/import', {
      key,
      browser_state: sealUnderKey(key, JSON.stringify(STATE)),
    });

    expect(refused).toMatchObject({ status: 503, body: { code: 'STORE_UNAVAILABLE' } });
    expect(existsSync(machine.statePath)).toBe(false);
    expect(existsSync(machine.choicePath)).toBe(false);
  });
});

describe('what the doorway logs of a browser state', () => {
  it('holds neither a key nor anything of a state, whether it is taken, handed out or refused', async () => {
    const machine = await operateMachine();
    const key = generateKey();
    const otherKey = generateKey();
    const marker = 'session-value-61930';
    const state: BrowserState = { cookies: [{ ...cookie('lasting', -1), value: marker }], origins: [] };

    const taken = await machine.operate('browser-state/import', {
      key,
      browser_state: sealUnderKey(key, JSON.stringify(state)),
    });
    const handedOut = await machine.operate('browser-state/export', { key });
    const refusals = [
      await machine.operate('browser-state/import', { key: otherKey, browser_state: sealUnderKey(key, marker) }),
      await machine.operate('browser-state/import', { key, browser_state: sealUnderKey(key, `{"cookies": ${marker}`) }),
      await machine.operate('browser-state/import', { key, browser_state: sealUnderKey(key, `["${marker}"]`) }),
      await machine.operate('browser-state/import', { key, browser_state: Buffer.from(marker).toString('base64') }),
    ];

    expect([taken.status, handedOut.status]).toEqual([200, 200]);
    expect(refusals.map((refusal) => (refusal.body as { code: string }).code)).toEqual([
      'BROWSER_STATE_UNREADABLE',
      'BROWSER_STATE_UNREADABLE',
      'BROWSER_STATE_UNREADABLE',
      'BROWSER_STATE_UNREADABLE',
    ]);
    const everythingSaid = [...machine.logger.lines, ...refusals.map((refusal) => JSON.stringify(refusal.body))].join(
      '\n'
    );
    for (const secret of [key, otherKey, machine.machineKey, marker]) {
      expect(everythingSaid).not.toContain(secret);
    }
  });
});

describe('the doorway of a machine', () => {
  it('names both operations over its browser state, and serves them on its owner socket', async () => {
    const layout = makeMachineLayout();
    await startMachine(layout);
    const operate: SendOperation = (operationPath, body) =>
      sendOperation(layout.configuration.ownerSocketPath, operationPath, body);

    const status = (await operate('status')).body as DoorwayStatus;
    const handedOut = await operate('browser-state/export', { key: generateKey() });
    const taken = await operate('browser-state/import', { key: generateKey(), browser_state: null });

    expect(status.operations).toContain('browser-state.export');
    expect(status.operations).toContain('browser-state.import');
    expect(handedOut).toEqual({ status: 200, body: { choice: 'UNSET', browser_state: null, is_trimmed: false } });
    expect(taken).toMatchObject({ status: 200, body: { choice: 'DISCARD' } });
    expect(readFileSync(join(layout.latchkeyDirectory, BROWSER_STATE_CHOICE_FILENAME), 'utf-8')).toBe('DISCARD\n');
  });
});
