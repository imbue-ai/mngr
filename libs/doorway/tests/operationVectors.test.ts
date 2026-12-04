import { existsSync, mkdirSync, readdirSync, readFileSync, utimesSync, writeFileSync } from 'node:fs';
import * as http from 'node:http';
import { dirname, join, relative } from 'node:path';

import { EncryptedStorage, generateKey } from 'latchkey';
import { afterAll, afterEach, describe, expect, it, vi } from 'vitest';

import { listenOnOwnerOnlySocket } from '../src/http.js';
import {
  BROWSER_STATE_CHOICE_FILENAME,
  BROWSER_STATE_FILENAME,
  CONFIG_FILENAME,
  DESKTOP_EGRESS_RULES_FILENAME,
  LIMITED_GRANTS_FILENAME,
  PERMISSIONS_FILENAME,
  PERMISSIONS_FORMAT_VERSION_FILENAME,
} from '../src/machine/files.js';
import { createSystemctlUpdaterUnit } from '../src/machine/updaterUnits.js';
import { createOperationRuntime, createOwnerOperations } from '../src/operations/operations.js';
import { machinePolicyLocation } from '../src/operations/policyLocation.js';
import { OPERATION_NAMES } from '../src/operations/types.js';
import { createOwnerRequestListener } from '../src/owner.js';
import { machineSeedPolicy } from '../src/policy/machinePolicy.js';
import { DESKTOP_POLICY_FORMAT_VERSION } from '../src/policy/policyFile.js';
import { SerialQueue } from '../src/serialQueue.js';
import {
  closeAfterTest,
  createRecordingLogger,
  type HttpAnswer,
  installStandInPlugin,
  makeTemporaryDirectory,
  openUnderKey,
  requestOverSocket,
  runLatchkey,
  standInSystemctlCallsPathOf,
  storeBearerToken,
  VECTORS_DIRECTORY,
  writeStandInCurl,
  writeStandInSystemctl,
} from './support.js';

/**
 * The cases of `tests/vectors/operations`, each run against the operations
 * of a doorway over a machine's directory. The same cases are run against
 * the handlers the desktop's backend answers the operations with, so the two
 * answer alike, but for the cases of what only a doorway serves.
 *
 * A case's policy is in the format those handlers write, which holds the
 * grants for third-party services and the ones for the user's computers
 * together. A machine's own doorway takes the second kind out of such a
 * policy as it starts, which its own tests hold it to, so the cases are run
 * against the operations alone, over a policy they keep in the format it is
 * given in.
 *
 * Run with `UPDATE_OPERATION_VECTORS=1` this writes the expected `status`,
 * `answer`, `files_after` and `handed_out` of each case that only a doorway
 * is run against, from what the operations do.
 */

const OPERATIONS_DIRECTORY = join(VECTORS_DIRECTORY, 'operations');
const CASE_FILE_NAMES = [
  'browser_state.json',
  'catalog.json',
  'credentials.json',
  'devices.json',
  'policy.json',
  'requests.json',
  'services.json',
  'snapshot.json',
  'update.json',
];
const IS_UPDATING = process.env['UPDATE_OPERATION_VECTORS'] === '1';
/** Stands for a value a case does not hold an implementation to. */
const ANY_VALUE = '<any>';
/** Stands, in a file of a case, for the path of the machine's policy. */
const POLICY_PATH_VALUE = '<policy>';
/** What the name of a connected desktop's record starts with. A machine keeps the records outside its latchkey directory. */
const DEVICE_RECORDS_PREFIX = 'devices/';
/** What the name of a file of the updater's state starts with, and of the one the doorway writes for the updater's unit. */
const UPDATE_STATE_PREFIX = 'update/';
const UPDATE_REQUEST_PREFIX = 'update-request/';
/** The file the doorway writes for that unit, which a case of the update is held to whether or not it names it. */
const UPDATE_REQUEST_FILE_NAME = `${UPDATE_REQUEST_PREFIX}request.env`;
const UPDATE_STATE_NAME = `${UPDATE_STATE_PREFIX}state.json`;
const UPDATE_UNFINISHED_NAME = `${UPDATE_STATE_PREFIX}unfinished`;
/** Stands for what the doorway ran systemctl with: the arguments of each run on a line of its own. */
const SYSTEMCTL_CALLS_NAME = 'systemctl.calls';
/** The version of the package the doorway of every case was started from. */
const PACKAGE_VERSION = '0.2.0';
const REQUESTS_DIRECTORY_NAME = 'permission_requests';
/** The files a case is held to whether or not it names them. */
const MACHINE_FILE_NAMES = [
  PERMISSIONS_FILENAME,
  PERMISSIONS_FORMAT_VERSION_FILENAME,
  CONFIG_FILENAME,
  DESKTOP_EGRESS_RULES_FILENAME,
];
/** The files a case of a machine's browser state is held to as well. */
const BROWSER_STATE_FILE_NAMES = [BROWSER_STATE_CHOICE_FILENAME, BROWSER_STATE_FILENAME];
const BROWSER_STATE_OPERATIONS_PREFIX = 'browser-state/';
const GRANT_LIMITED_OPERATION = 'requests/grant-limited';
/** The files a case gives as their text, which is compared without the whitespace around it. */
const TEXT_FILE_NAMES: ReadonlySet<string> = new Set([PERMISSIONS_FORMAT_VERSION_FILENAME, BROWSER_STATE_CHOICE_FILENAME]);
const READ_OPERATIONS: ReadonlySet<string> = new Set(['snapshot', 'catalog', 'devices', 'requests', 'update']);
// The plugins a machine's package installs, which the cases take every machine to have.
const PINNED_PLUGINS: readonly (readonly [string, string])[] = (
  JSON.parse(readFileSync(new URL('../src/data/service_plugins.json', import.meta.url), 'utf-8')) as {
    services: { service_name: string; display_name: string }[];
  }[]
).flatMap((plugin) => plugin.services.map((service) => [service.service_name, service.display_name] as const));

interface StoredAccount {
  readonly service: string;
  readonly account: string;
}

interface OperationCase {
  readonly name: string;
  readonly operation: string;
  readonly body: unknown;
  /** `doorway` for a case of what only a doorway serves, which the backend's handlers are not run against. */
  readonly only?: 'doorway';
  /** The time the machine's clock reads while the case runs, for a case whose answer depends on it. */
  readonly now?: string;
  readonly files_before?: Readonly<Record<string, unknown>>;
  readonly accounts_before?: readonly StoredAccount[];
  status: number;
  answer: unknown;
  /** The state the answer's `browser_state` holds, once it is opened with the key the body names. */
  handed_out?: unknown;
  files_after?: Readonly<Record<string, unknown>>;
  readonly accounts_after?: readonly StoredAccount[];
}

interface CaseFile {
  readonly cases: OperationCase[];
}

interface NamedCase {
  /** The file the case is in and its own name, which together name it among all the cases. */
  readonly title: string;
  readonly vector: OperationCase;
}

function listCaseFileNames(): readonly string[] {
  return readdirSync(OPERATIONS_DIRECTORY)
    .filter((fileName) => fileName.endsWith('.json'))
    .sort();
}

const CASE_FILE_BY_NAME: ReadonlyMap<string, CaseFile> = new Map(
  listCaseFileNames().map((fileName) => [
    fileName,
    JSON.parse(readFileSync(join(OPERATIONS_DIRECTORY, fileName), 'utf-8')) as CaseFile,
  ])
);

const CASES: readonly NamedCase[] = [...CASE_FILE_BY_NAME].flatMap(([fileName, file]) =>
  file.cases.map((vector) => ({ title: `${fileName}: ${vector.name}`, vector }))
);

function isRecord(value: unknown): value is Readonly<Record<string, unknown>> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** `actual` with the wildcard wherever `expected` holds it, so that the two compare equal exactly when the rest does. */
function withWildcards(expected: unknown, actual: unknown): unknown {
  if (expected === ANY_VALUE) {
    return ANY_VALUE;
  }
  if (Array.isArray(expected) && Array.isArray(actual)) {
    return actual.map((item: unknown, index) => withWildcards(expected[index], item));
  }
  if (isRecord(expected) && isRecord(actual)) {
    return Object.fromEntries(Object.entries(actual).map(([key, value]) => [key, withWildcards(expected[key], value)]));
  }
  return actual;
}

/** `value` with every text that is `text` written as `replacement`, however deep it is. */
function withTextReplaced(value: unknown, text: string, replacement: string): unknown {
  if (value === text) {
    return replacement;
  }
  if (Array.isArray(value)) {
    return value.map((item: unknown) => withTextReplaced(item, text, replacement));
  }
  if (isRecord(value)) {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, withTextReplaced(item, text, replacement)])
    );
  }
  return value;
}

/** A file's content as a case gives it: JSON as the value, anything else as the text. */
function contentOf(given: unknown): string {
  return typeof given === 'string' ? given : JSON.stringify(given);
}

function compareAccounts(left: StoredAccount, right: StoredAccount): number {
  const leftKey = `${left.service}\0${left.account}`;
  const rightKey = `${right.service}\0${right.account}`;
  return leftKey < rightKey ? -1 : leftKey > rightKey ? 1 : 0;
}

interface MachineDirectories {
  readonly latchkeyDirectory: string;
  /** Where the machine keeps the records of its connected desktops. */
  readonly devicesDirectory: string;
  /** Where the updater keeps its state, and where the doorway writes what the updater's unit is to do. */
  readonly updateStateDirectory: string;
  readonly updateRequestDirectory: string;
  /** The stand-in for systemctl the doorway starts that unit with. */
  readonly systemctlPath: string;
  readonly policyPath: string;
}

interface OperatedMachine extends MachineDirectories {
  readonly encryptionKey: string;
  readonly ownerSocketPath: string;
}

/** Whether a case is of the update of the doorway itself. */
function isUpdateCase(vector: OperationCase): boolean {
  return vector.operation === 'update';
}

/**
 * When the updater wrote the mark of the unfinished run of a case that names
 * its time: when the run the state names started, which is when an updater
 * that was not cut short since wrote it, and else at the case's time.
 */
function markedAtOf(vector: OperationCase): Date {
  const state = vector.files_before?.[UPDATE_STATE_NAME];
  const lastRun = isRecord(state) ? state['last_run'] : undefined;
  const startedAt = isRecord(lastRun) ? lastRun['started_at'] : undefined;
  return new Date(typeof startedAt === 'string' ? startedAt : (vector.now ?? Date.now()));
}

/** Whether a case's file is one of the update of the doorway itself, which is outside the machine's latchkey directory. */
function isUpdateFile(name: string): boolean {
  return name.startsWith(UPDATE_STATE_PREFIX) || name.startsWith(UPDATE_REQUEST_PREFIX) || name === SYSTEMCTL_CALLS_NAME;
}

function pathOfCaseFile(machine: MachineDirectories, name: string): string {
  if (name === SYSTEMCTL_CALLS_NAME) {
    return standInSystemctlCallsPathOf(machine.systemctlPath);
  }
  for (const [prefix, directory] of [
    [DEVICE_RECORDS_PREFIX, machine.devicesDirectory],
    [UPDATE_STATE_PREFIX, machine.updateStateDirectory],
    [UPDATE_REQUEST_PREFIX, machine.updateRequestDirectory],
  ] as const) {
    if (name.startsWith(prefix)) {
      return join(directory, name.slice(prefix.length));
    }
  }
  return join(machine.latchkeyDirectory, name);
}

/** The text of a file of the update as a case writes it: the JSON a `.json` file parses to, and any other text as it is. */
function updateFileValueOf(name: string, text: string): unknown {
  if (!name.endsWith('.json')) {
    return text;
  }
  try {
    return JSON.parse(text) as unknown;
  } catch (error) {
    if (error instanceof SyntaxError) {
      return text;
    }
    throw error;
  }
}

/** The JSON an encrypted file holds under `key`. */
function readEncryptedJson(key: string, path: string): unknown {
  return JSON.parse(new EncryptedStorage(key).readFile(path) ?? 'null');
}

/**
 * A machine's file as a case writes it: null for none, the stamp and the
 * choice about a browser as their text without the newline a doorway writes
 * after it, the browser state as the state the machine's key opens it to,
 * and any other as the JSON it parses to. A file of the update that is not
 * JSON is its text.
 */
function readCaseFile(machine: OperatedMachine, name: string): unknown {
  const path = pathOfCaseFile(machine, name);
  if (!existsSync(path)) {
    return null;
  }
  if (name === BROWSER_STATE_FILENAME) {
    return readEncryptedJson(machine.encryptionKey, path);
  }
  const text = readFileSync(path, 'utf-8');
  if (isUpdateFile(name)) {
    return updateFileValueOf(name, text);
  }
  return TEXT_FILE_NAMES.has(name)
    ? text.trim()
    : withTextReplaced(JSON.parse(text), machine.policyPath, POLICY_PATH_VALUE);
}

/**
 * The state an answer hands out, opened with the key the case's body names,
 * or null for an answer that hands none out.
 */
function stateHandedOut(vector: OperationCase, answer: unknown): unknown {
  const sealed = isRecord(answer) ? answer['browser_state'] : null;
  if (typeof sealed !== 'string' || !isRecord(vector.body) || typeof vector.body['key'] !== 'string') {
    return null;
  }
  return JSON.parse(openUnderKey(vector.body['key'], sealed));
}

/**
 * An answer as two deliveries are held to the same one. A state is encrypted
 * anew each time it is handed out, so it is compared as the state it holds.
 */
function comparableAnswer(vector: OperationCase, answer: unknown): unknown {
  return isRecord(answer) && typeof answer['browser_state'] === 'string'
    ? { ...answer, browser_state: stateHandedOut(vector, answer) }
    : answer;
}

/** The network of a case, which publishes no well-known document: a case reads nothing from a real one. */
function publishNoDocument(): Promise<null> {
  return Promise.resolve(null);
}

/** Serve the operations over a machine's directory that holds a case's files, with the plugins every machine has. */
async function operateMachine(vector: OperationCase): Promise<OperatedMachine> {
  const root = makeTemporaryDirectory();
  const latchkeyDirectory = join(root, 'home', '.latchkey');
  mkdirSync(latchkeyDirectory, { recursive: true, mode: 0o700 });
  const policyLocation = {
    ...machinePolicyLocation(latchkeyDirectory),
    formatVersion: DESKTOP_POLICY_FORMAT_VERSION,
  };
  const directories: MachineDirectories = {
    latchkeyDirectory,
    devicesDirectory: join(root, 'run', 'devices'),
    updateStateDirectory: join(root, 'update', 'state'),
    updateRequestDirectory: join(root, 'update', 'request'),
    systemctlPath: join(root, 'systemctl'),
    policyPath: policyLocation.permissionsPath,
  };
  const encryptionKey = generateKey();
  for (const [name, given] of Object.entries(vector.files_before ?? {})) {
    const path = pathOfCaseFile(directories, name);
    mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
    if (name === BROWSER_STATE_FILENAME) {
      // A case gives the state itself, which a machine keeps under its own key.
      new EncryptedStorage(encryptionKey).writeFile(path, JSON.stringify(given));
    } else {
      writeFileSync(path, contentOf(withTextReplaced(given, POLICY_PATH_VALUE, directories.policyPath)), {
        mode: 0o600,
      });
    }
    if (vector.now !== undefined && name.startsWith(UPDATE_STATE_PREFIX)) {
      // The updater wrote its files by the clock the case runs at, whatever the time is while the test runs.
      const writtenAt = name === UPDATE_UNFINISHED_NAME ? markedAtOf(vector) : new Date(vector.now);
      utimesSync(path, writtenAt, writtenAt);
    }
  }
  // Notes what the doorway ran it with, which a case of the update holds to nothing: a read starts no unit.
  writeStandInSystemctl(directories.systemctlPath);
  for (const [pluginName, displayName] of PINNED_PLUGINS) {
    installStandInPlugin(latchkeyDirectory, pluginName, displayName);
  }
  // A case's accounts are checked against no network: every check is answered that the account works.
  const curlPath = writeStandInCurl(200);
  const logger = createRecordingLogger();
  const operations = createOwnerOperations(
    createOperationRuntime(
      {
        logger,
        latchkeyDirectory,
        isStoreShared: false,
        readEncryptionKey: () => encryptionKey,
        latchkeyVariables: (directory, key) => ({
          LATCHKEY_DIRECTORY: directory,
          LATCHKEY_ENCRYPTION_KEY: key,
          LATCHKEY_DISABLE_COUNTING: '1',
          LATCHKEY_CURL: curlPath,
        }),
        resolvePolicy: () => policyLocation,
        seedPolicy: machineSeedPolicy,
        scratchDirectory: { path: join(root, 'run'), isRamBackedRequired: false },
        devicesDirectory: { path: directories.devicesDirectory, isRamBackedRequired: false },
        isBrowserStateServed: true,
        update: {
          packageVersion: PACKAGE_VERSION,
          stateDirectory: directories.updateStateDirectory,
          requestDirectory: directories.updateRequestDirectory,
          unit: createSystemctlUpdaterUnit(directories.systemctlPath),
        },
        fetchJson: publishNoDocument,
        thisComputer: null,
        announceRequestsChanged: () => undefined,
      },
      new SerialQueue()
    )
  );
  const ownerSocketPath = join(root, 'owner.sock');
  const server = closeAfterTest(http.createServer(createOwnerRequestListener([operations.route], logger)));
  await listenOnOwnerOnlySocket(server, ownerSocketPath);
  return { ...directories, encryptionKey, ownerSocketPath };
}

async function listAccounts(machine: OperatedMachine): Promise<readonly StoredAccount[]> {
  if (!existsSync(join(machine.latchkeyDirectory, 'credentials.json.enc'))) {
    return [];
  }
  const listed = await runLatchkey(machine.latchkeyDirectory, machine.encryptionKey, ['auth', 'list', '--offline']);
  const accountsByService = JSON.parse(listed.stdout) as Record<string, Record<string, unknown>>;
  return Object.entries(accountsByService)
    .flatMap(([service, accounts]) => Object.keys(accounts).map((account) => ({ service, account })))
    .sort(compareAccounts);
}

function listFilesUnder(directory: string): readonly string[] {
  if (!existsSync(directory)) {
    return [];
  }
  return readdirSync(directory, { recursive: true, withFileTypes: true })
    .filter((entry) => entry.isFile())
    .map((entry) => relative(directory, join(entry.parentPath, entry.name)))
    .sort();
}

/**
 * The files of a machine a case can be about: the ones every case is held
 * to, the ones it started with, every request, verdict and record of a
 * desktop the machine keeps, every file of the update of its doorway, and
 * for a case of its browser state, that state and the choice about it.
 */
function filesKeptBy(machine: OperatedMachine, vector: OperationCase): Readonly<Record<string, unknown>> {
  const requestsDirectory = join(machine.latchkeyDirectory, REQUESTS_DIRECTORY_NAME);
  const names = new Set([
    ...MACHINE_FILE_NAMES,
    ...Object.keys(vector.files_before ?? {}),
    ...(vector.operation.startsWith(BROWSER_STATE_OPERATIONS_PREFIX) ? BROWSER_STATE_FILE_NAMES : []),
    ...(vector.operation === GRANT_LIMITED_OPERATION ? [LIMITED_GRANTS_FILENAME] : []),
    ...listFilesUnder(requestsDirectory).map((name) => `${REQUESTS_DIRECTORY_NAME}/${name}`),
    ...listFilesUnder(machine.devicesDirectory).map((name) => `${DEVICE_RECORDS_PREFIX}${name}`),
    ...listFilesUnder(machine.updateStateDirectory).map((name) => `${UPDATE_STATE_PREFIX}${name}`),
    ...(isUpdateCase(vector) ? [UPDATE_REQUEST_FILE_NAME] : []),
  ]);
  return Object.fromEntries([...names].map((name) => [name, readCaseFile(machine, name)]));
}

/**
 * What a case of the update is held to beside the files the machine keeps:
 * what the doorway ran systemctl with, which is no file of the machine's.
 */
function unitsStartedBy(machine: OperatedMachine, vector: OperationCase): Readonly<Record<string, unknown>> {
  return isUpdateCase(vector) ? { [SYSTEMCTL_CALLS_NAME]: readCaseFile(machine, SYSTEMCTL_CALLS_NAME) } : {};
}

/**
 * `answer` with the wildcard in place of what no case holds a doorway to: a
 * refusal's sentence and what latchkey said, the catalog's version, when a
 * desktop was last heard from, which is the time its record was written, and
 * the bytes of a browser state, which is encrypted anew each time it is
 * handed out.
 */
function withNothingHeld(status: number, answer: unknown): unknown {
  if (!isRecord(answer)) {
    return answer;
  }
  if (status >= 400) {
    return { ...answer, error: ANY_VALUE, detail: ANY_VALUE };
  }
  const { snapshot, devices } = answer;
  return {
    ...answer,
    ...(typeof answer['browser_state'] === 'string' ? { browser_state: ANY_VALUE } : {}),
    ...(isRecord(snapshot) ? { snapshot: { ...snapshot, catalog_version: ANY_VALUE } } : {}),
    ...(Array.isArray(devices)
      ? { devices: devices.map((device: unknown) => ({ ...(isRecord(device) ? device : {}), last_seen_at: ANY_VALUE })) }
      : {}),
  };
}

/** The text of a file of cases, written as the test in `apps/minds` writes one, which writes a whole file again. */
function caseFileTextOf(file: CaseFile): string {
  const text = JSON.stringify(file, null, 2).replace(
    /[^\x00-\x7f]/g,
    (character) => `\\u${character.charCodeAt(0).toString(16).padStart(4, '0')}`
  );
  return `${text}\n`;
}

afterEach(() => {
  vi.useRealTimers();
});

afterAll(() => {
  if (!IS_UPDATING) {
    return;
  }
  for (const [fileName, file] of CASE_FILE_BY_NAME) {
    if (file.cases.some((vector) => vector.only === 'doorway')) {
      writeFileSync(join(OPERATIONS_DIRECTORY, fileName), caseFileTextOf(file));
    }
  }
});

describe('the operation vectors themselves', () => {
  it('are in the files they are kept in, each of which holds a case', () => {
    expect([...CASE_FILE_BY_NAME.keys()]).toEqual(CASE_FILE_NAMES);
    for (const [fileName, file] of CASE_FILE_BY_NAME) {
      expect(file.cases.length, fileName).toBeGreaterThan(0);
    }
  });

  it('name each case once', () => {
    const titles = CASES.map((namedCase) => namedCase.title);

    expect(new Set(titles).size).toBe(titles.length);
  });

  it('hold a case of every operation a client of the owner sends', () => {
    const operationsWithCase = new Set(CASES.map((namedCase) => namedCase.vector.operation));

    // The machine group is sent by whoever sets a workspace up, to a role's own listeners, which no case has.
    const operationsWithNone = OPERATION_NAMES.filter((name) => !name.startsWith('machine.'))
      .map((name) => name.replaceAll('.', '/'))
      .filter((operation) => !operationsWithCase.has(operation));

    expect(operationsWithNone).toEqual([]);
  });
});

describe('the operations answer each operation vector', () => {
  it.each(CASES)('$title', async ({ vector }) => {
    if (vector.now !== undefined) {
      // The clock alone is set: a timer that never ran would hold a request up.
      vi.useFakeTimers({ toFake: ['Date'], now: new Date(vector.now) });
    }
    const machine = await operateMachine(vector);
    for (const { service, account } of vector.accounts_before ?? []) {
      await storeBearerToken(
        machine.latchkeyDirectory,
        machine.encryptionKey,
        service,
        account,
        'a-token-whose-value-does-not-matter'
      );
    }

    const isRead = READ_OPERATIONS.has(vector.operation);
    const deliver = (): Promise<HttpAnswer> =>
      requestOverSocket(machine.ownerSocketPath, {
        method: isRead ? 'GET' : 'POST',
        path: `/doorway/v1/${vector.operation}`,
        body: isRead ? undefined : JSON.stringify(vector.body),
      });
    const answer = await deliver();

    const answered: unknown = JSON.parse(answer.body);
    if (IS_UPDATING && vector.only === 'doorway') {
      vector.status = answer.status;
      vector.answer = withNothingHeld(answer.status, answered);
      const handedOut = stateHandedOut(vector, answered);
      if (handedOut !== null) {
        vector.handed_out = handedOut;
      }
      vector.files_after = { ...filesKeptBy(machine, vector), ...unitsStartedBy(machine, vector) };
      return;
    }
    expect(withWildcards(vector.answer, answered)).toEqual(vector.answer);
    expect(answer.status).toBe(vector.status);
    if (vector.handed_out !== undefined) {
      expect(stateHandedOut(vector, answered)).toEqual(vector.handed_out);
    }
    for (const [name, expected] of Object.entries(vector.files_after ?? {})) {
      expect(readCaseFile(machine, name), name).toEqual(expected);
    }
    if (vector.accounts_after !== undefined) {
      expect(await listAccounts(machine)).toEqual([...vector.accounts_after].sort(compareAccounts));
    }
    if (isRead) {
      return;
    }

    // A request to a remote machine may be sent again after a transport failure, so a second delivery changes nothing.
    const filesAfterFirst = filesKeptBy(machine, vector);
    const accountsAfterFirst = await listAccounts(machine);
    const second = await deliver();

    expect(comparableAnswer(vector, JSON.parse(second.body)), 'the answer to a second delivery').toEqual(
      comparableAnswer(vector, answered)
    );
    expect(second.status, 'the status of a second delivery').toBe(answer.status);
    expect(filesKeptBy(machine, vector), 'the files after a second delivery').toEqual(filesAfterFirst);
    expect(await listAccounts(machine), 'the accounts after a second delivery').toEqual(accountsAfterFirst);
  });
});
