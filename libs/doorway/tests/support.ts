import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import * as http from 'node:http';
import type * as net from 'node:net';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { EncryptedStorage, generateKey, runCli, type CliResult } from 'latchkey';
import { afterEach, vi } from 'vitest';

import type { DesktopConfiguration, MachineConfiguration } from '../src/configuration.js';
import { startDesktopDoorway } from '../src/desktopRole.js';
import { listenOnOwnerOnlySocket } from '../src/http.js';
import type { Logger } from '../src/logging.js';
import { startMachineDoorway } from '../src/machineRole.js';
import type { OperationHost } from '../src/operations/host.js';
import { createOperationRuntime, createOwnerOperations } from '../src/operations/operations.js';
import { machinePolicyLocation } from '../src/operations/policyLocation.js';
import { createOwnerRequestListener, type OwnerRoute } from '../src/owner.js';
import { agentBaselinePolicy } from '../src/policy/baseline.js';
import type { JsonObject } from '../src/policy/json.js';
import { machineSeedPolicy } from '../src/policy/machinePolicy.js';
import { SerialQueue } from '../src/serialQueue.js';
import type { RunningDesktopDoorway, RunningDoorway } from '../src/running.js';

const TESTS_DIRECTORY = dirname(fileURLToPath(import.meta.url));
export const EXTENSION_DATA_FIXTURE_DIRECTORY = join(TESTS_DIRECTORY, 'fixtures', 'extension_data');
export const VECTORS_DIRECTORY = join(TESTS_DIRECTORY, 'vectors');
const STAND_IN_PLUGIN_TEMPLATE_PATH = join(TESTS_DIRECTORY, 'fixtures', 'stand_in_plugin.js.template');
export const DESKTOP_GATEWAY_PASSWORD = 'desktop-password-47120';
export const DESKTOP_DEVICE_ID = 'host-desktop-90213';

const temporaryDirectories: string[] = [];
const runningDoorways: RunningDoorway[] = [];
const standaloneServers: http.Server[] = [];
const environmentBeforeTest = new Map<string, string | undefined>();

afterEach(async () => {
  // Every doorway is stopped and everything below undone even when one stop fails, which is reported after.
  const stops = await Promise.allSettled(runningDoorways.splice(0).map((doorway) => doorway.stop()));
  await Promise.all(
    standaloneServers.splice(0).map(
      (server) =>
        new Promise<void>((resolve) => {
          server.closeAllConnections();
          server.close(() => {
            resolve();
          });
        })
    )
  );
  for (const directory of temporaryDirectories.splice(0)) {
    rmSync(directory, { recursive: true, force: true });
  }
  for (const [name, value] of environmentBeforeTest) {
    if (value === undefined) {
      delete process.env[name];
    } else {
      process.env[name] = value;
    }
  }
  environmentBeforeTest.clear();
  const failedStop = stops.find((stop) => stop.status === 'rejected');
  if (failedStop !== undefined) {
    throw failedStop.reason;
  }
});

/**
 * Set a variable of this process until the test ends. The extension files
 * read their directories from the environment and not from a doorway's
 * configuration, so a doorway started in the test's own process needs them
 * set as the process that starts a real one sets them.
 */
export function setEnvironmentForTest(name: string, value: string): void {
  if (!environmentBeforeTest.has(name)) {
    environmentBeforeTest.set(name, process.env[name]);
  }
  process.env[name] = value;
}

/** A directory of this test's own under the one given, removed when the test ends. */
export function makeTemporaryDirectory(parentDirectory: string = tmpdir()): string {
  const directory = mkdtempSync(join(parentDirectory, 'doorway-test-'));
  temporaryDirectories.push(directory);
  return directory;
}

/** Stop a doorway when the test ends, whatever the test did with it. */
export function stopAfterTest<T extends RunningDoorway>(doorway: T): T {
  runningDoorways.push(doorway);
  return doorway;
}

export interface RecordingLogger extends Logger {
  readonly lines: string[];
}

export function createRecordingLogger(): RecordingLogger {
  const lines: string[] = [];
  return {
    lines,
    info: (message) => lines.push(`INFO ${message}`),
    warning: (message) => lines.push(`WARNING ${message}`),
    error: (message) => lines.push(`ERROR ${message}`),
  };
}

/** Listen on a loopback port the system chooses, and answer the port. */
export function listenOnLoopback(server: net.Server): Promise<number> {
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const address = server.address();
      if (address !== null && typeof address === 'object') {
        resolve(address.port);
      } else {
        reject(new Error('The server reported no port.'));
      }
    });
  });
}

/** Keep a server of the test's own listening until the test ends. */
export function closeAfterTest<T extends http.Server>(server: T): T {
  standaloneServers.push(server);
  return server;
}

/**
 * Let the wait before a doorway's retry pass on the timers a test faked,
 * then wait on real ones until `assertion` holds: the retry binds a real
 * port, which no faked timer brings about.
 */
export async function pastRetryWait(assertion: () => Promise<void>): Promise<void> {
  await vi.advanceTimersByTimeAsync(60_000);
  vi.useRealTimers();
  await vi.waitFor(assertion, { timeout: 10_000, interval: 20 });
}

/** The environment the package's unit gives a machine's doorway. */
export const MACHINE_ENVIRONMENT: Readonly<Record<string, string>> = {
  LATCHKEY_DIRECTORY: '/root/.latchkey',
  DOORWAY_RUNTIME_DIRECTORY: '/run/mngr-latchkey',
  LATCHKEY_EXTENSION_DEVICES_DIR: '/run/mngr-latchkey/devices',
  DOORWAY_OWNER_SOCKET_PATH: '/run/imbue-doorway/owner.sock',
  DOORWAY_AGENT_LISTEN_PORT: '1989',
  DOORWAY_GENERATION_FILE: '/etc/mngr-machine/generation',
  DOORWAY_PACKAGE_VERSION: '0.1.0',
  DOORWAY_SIGNED_LISTEN_PORT: '1990',
  DOORWAY_AUTHORIZED_KEYS_PATH: '/root/.ssh/authorized_keys',
  DOORWAY_ANSWER_KEY_PATH: '/root/.latchkey/doorway_answer_key',
  DOORWAY_UPDATE_STATE_DIRECTORY: '/var/lib/imbue-doorway/update',
  DOORWAY_UPDATE_REQUEST_DIRECTORY: '/run/imbue-doorway-update',
  DOORWAY_HEALTH_FILE: '/run/imbue-doorway/health',
  DOORWAY_SYSTEMCTL_PATH: '/usr/bin/systemctl',
};

export interface MachineLayout {
  readonly root: string;
  readonly latchkeyDirectory: string;
  readonly configuration: MachineConfiguration;
}

/** Start the doorway of a machine, and stop it when the test ends. */
export async function startMachine(layout: MachineLayout, logger: Logger = createRecordingLogger()): Promise<RunningDoorway> {
  setEnvironmentForTest('LATCHKEY_DIRECTORY', layout.configuration.latchkeyDirectory);
  setEnvironmentForTest('LATCHKEY_EXTENSION_DEVICES_DIR', layout.configuration.devicesDirectory);
  return stopAfterTest(await startMachineDoorway(layout.configuration, logger));
}

/** A machine's directories under one temporary root, with an agent listener that takes whatever port is free. */
export function makeMachineLayout(): MachineLayout {
  const root = makeTemporaryDirectory();
  const latchkeyDirectory = join(root, 'home', '.latchkey');
  mkdirSync(latchkeyDirectory, { recursive: true, mode: 0o700 });
  const runtimeDirectory = join(root, 'run');
  return {
    root,
    latchkeyDirectory,
    configuration: {
      role: 'machine',
      latchkeyDirectory,
      latchkeyVariables: {},
      maxBodySizeBytes: 1024 * 1024,
      runtimeDirectory,
      devicesDirectory: join(runtimeDirectory, 'devices'),
      isRamBackedRuntimeDirectoryRequired: false,
      ownerSocketPath: join(root, 'owner.sock'),
      agentListenPort: 0,
      generationFilePath: join(root, 'generation'),
      packageVersion: '0.0.0+vectors',
      signedListenPort: 0,
      authorizedKeysPath: join(root, 'ssh', 'authorized_keys'),
      answerKeyPath: join(latchkeyDirectory, 'doorway_answer_key'),
      updateStateDirectory: join(root, 'update', 'state'),
      updateRequestDirectory: join(root, 'update', 'request'),
      healthFilePath: join(root, 'doorway', 'health'),
      // No program is here until a test puts a stand-in for systemctl at it.
      systemctlPath: join(root, 'systemctl'),
    },
  };
}

/** What the updater writes of a run, which is a run as it is answered without the end of its log. */
export interface UpdaterRunFile {
  readonly target_version: string;
  readonly from_version: string;
  readonly channel: string;
  readonly started_at: string;
  readonly finished_at: string | null;
  readonly outcome: string | null;
  readonly reason: string | null;
  readonly is_way_back_kept: boolean;
}

/** What the updater writes to state.json, and the doorway reads from it. */
export interface UpdaterStateFile {
  readonly installed_version: string;
  readonly activity: string;
  readonly last_run: UpdaterRunFile | null;
}

/** What a stand-in noted at `callsPath` of each run of it so far, in order: one line a run, and none before the first. */
export function readRecordedCalls(callsPath: string): readonly string[] {
  return existsSync(callsPath) ? readFileSync(callsPath, 'utf-8').split('\n').slice(0, -1) : [];
}

export interface StandInSystemctl {
  /** The arguments of each run of the stand-in so far, in order, each run's joined by spaces. */
  readCalls(): readonly string[];
}

/** Where a stand-in for systemctl at `path` notes what it was run with. */
export function standInSystemctlCallsPathOf(path: string): string {
  return `${path}.calls`;
}

/**
 * Put a program that stands in for systemctl at `path`: it notes the
 * arguments it was run with, and then runs `script`, which decides how
 * it ends.
 */
export function writeStandInSystemctl(path: string, script = ''): StandInSystemctl {
  const callsPath = standInSystemctlCallsPathOf(path);
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, `#!/bin/sh\nprintf '%s\\n' "$*" >> '${callsPath}'\n${script}\n`);
  chmodSync(path, 0o755);
  return { readCalls: () => readRecordedCalls(callsPath) };
}

/**
 * The lines of a shell script that wait until the file at `gatePath` is
 * there. They stop waiting by themselves after a while, so a test that fails
 * before it writes the file leaves no process behind.
 */
export function shellWaitFor(gatePath: string): string {
  return (
    'waits=0\n' +
    `while [ ! -e '${gatePath}' ] && [ "$waits" -lt 600 ]; do sleep 0.05; waits=$((waits + 1)); done`
  );
}

/**
 * What a doorway's operations are carried out over, for a latchkey directory
 * of the test's own under a key made for it, with `overrides` in place of
 * whatever the test drives itself.
 */
export function makeOperationHost(overrides: Partial<OperationHost> = {}): OperationHost {
  const root = makeTemporaryDirectory();
  const latchkeyDirectory = join(root, 'latchkey');
  mkdirSync(latchkeyDirectory, { mode: 0o700 });
  const encryptionKey = generateKey();
  return {
    logger: createRecordingLogger(),
    latchkeyDirectory,
    isStoreShared: false,
    readEncryptionKey: () => encryptionKey,
    latchkeyVariables: (directory, key) => ({
      LATCHKEY_DIRECTORY: directory,
      LATCHKEY_ENCRYPTION_KEY: key,
      LATCHKEY_DISABLE_COUNTING: '1',
    }),
    resolvePolicy: () => machinePolicyLocation(latchkeyDirectory),
    seedPolicy: machineSeedPolicy,
    scratchDirectory: { path: join(root, 'run'), isRamBackedRequired: false },
    devicesDirectory: null,
    isBrowserStateServed: false,
    update: null,
    fetchJson: () => Promise.resolve(null),
    thisComputer: null,
    announceRequestsChanged: () => undefined,
    ...overrides,
  };
}

/** How a test sends one owner operation: its path after `/doorway/v1/`, with `GET` when it has no body. */
export type SendOperation = (operationPath: string, body?: unknown) => Promise<OperationAnswer>;

/** Serve one route of an owner side on a socket of the test's own until the test ends, and answer how to send to it. */
export async function serveOwnerRoute(
  route: OwnerRoute,
  logger: Logger = createRecordingLogger()
): Promise<SendOperation> {
  const socketPath = join(makeTemporaryDirectory(), 'owner.sock');
  const server = closeAfterTest(http.createServer(createOwnerRequestListener([route], logger)));
  await listenOnOwnerOnlySocket(server, socketPath);
  return (operationPath, body) => sendOperation(socketPath, operationPath, body);
}

/** Serve the owner operations of a doorway over `host`, with turns of their own, until the test ends. */
export function serveOperations(host: OperationHost): Promise<SendOperation> {
  const operations = createOwnerOperations(createOperationRuntime(host, new SerialQueue()));
  return serveOwnerRoute(operations.route, host.logger);
}

export interface DesktopDirectories {
  readonly latchkeyDirectory: string;
  readonly adminPermissionsPath: string;
  readonly defaultPermissionsPath: string;
}

/**
 * A computer's latchkey directory under one temporary root, with the two
 * permissions files its backend writes: the admin's, which allows anything,
 * and the default, which allows nothing.
 */
export function makeDesktopDirectories(): DesktopDirectories {
  const latchkeyDirectory = join(makeTemporaryDirectory(), 'latchkey');
  const pluginDataDirectory = join(latchkeyDirectory, 'mngr_latchkey');
  mkdirSync(pluginDataDirectory, { recursive: true, mode: 0o700 });
  const adminPermissionsPath = join(pluginDataDirectory, 'latchkey_admin_permissions.json');
  const defaultPermissionsPath = join(pluginDataDirectory, 'latchkey_default_permissions.json');
  writeFileSync(adminPermissionsPath, JSON.stringify({ rules: [{ any: ['any'] }] }));
  writeFileSync(defaultPermissionsPath, JSON.stringify({ rules: [] }));
  return { latchkeyDirectory, adminPermissionsPath, defaultPermissionsPath };
}

export interface DesktopLayout {
  readonly configuration: DesktopConfiguration;
  readonly adminToken: string;
}

/** A computer's doorway as its backend configures it, over directories of the test's own. */
export async function makeDesktopLayout(): Promise<DesktopLayout> {
  const { latchkeyDirectory, adminPermissionsPath, defaultPermissionsPath } = makeDesktopDirectories();
  const encryptionKey = generateKey();
  return {
    configuration: {
      role: 'desktop',
      latchkeyDirectory,
      // What the backend starts the doorway with, as it starts a gateway.
      latchkeyVariables: {
        LATCHKEY_DIRECTORY: latchkeyDirectory,
        LATCHKEY_ENCRYPTION_KEY: encryptionKey,
        LATCHKEY_GATEWAY_LISTEN_PASSWORD: DESKTOP_GATEWAY_PASSWORD,
        LATCHKEY_PERMISSIONS_CONFIG: defaultPermissionsPath,
        LATCHKEY_PASSTHROUGH_UNKNOWN: '1',
        LATCHKEY_APP_NAME_PREFIX: 'Imbue',
        LATCHKEY_DISABLE_COUNTING: '1',
      },
      maxBodySizeBytes: 1024 * 1024,
      encryptionKey,
      listenHost: '127.0.0.1',
      agentListenPort: 0,
      ownerSocketPath: join(makeTemporaryDirectory(), 'owner.sock'),
      hostsDirectory: join(latchkeyDirectory, 'mngr_latchkey', 'hosts'),
      parentProcessId: null,
      localDeviceId: DESKTOP_DEVICE_ID,
      signedListener: null,
    },
    adminToken: await mintPermissionsToken(latchkeyDirectory, encryptionKey, adminPermissionsPath),
  };
}

/** Set what the process that starts a computer's doorway sets, and the extension files read as they are imported. */
export function setDesktopExtensionEnvironmentForTest(): void {
  setEnvironmentForTest('DOORWAY_EXTENSION_DATA_DIRECTORY', EXTENSION_DATA_FIXTURE_DIRECTORY);
  setEnvironmentForTest('LATCHKEY_EXTENSION_LOCAL_DEVICE_ID', DESKTOP_DEVICE_ID);
  setEnvironmentForTest('LATCHKEY_EXTENSION_LOCAL_DEVICE_HOSTNAME', 'laptop.local');
}

/** Start the doorway of a computer, and stop it when the test ends. */
export async function startDesktop(
  configuration: DesktopConfiguration,
  logger: Logger = createRecordingLogger()
): Promise<RunningDesktopDoorway> {
  setEnvironmentForTest('LATCHKEY_DIRECTORY', configuration.latchkeyDirectory);
  return stopAfterTest(await startDesktopDoorway(configuration, logger));
}

export const MACHINE_GATEWAY_PASSWORD = 'machine-password-83617';
export const GATEWAY_PASSWORD_HEADER_NAME = 'X-Latchkey-Gateway-Password';
export const GATEWAY_TOKEN_HEADER_NAME = 'X-Latchkey-Gateway-Permissions-Override';

/**
 * Give a machine whose doorway runs its gateway's password and an address to
 * bind, as a desktop's first pass does, and answer the port its agents then
 * reach it on.
 */
export async function provisionMachine(
  layout: MachineLayout,
  doorway: RunningDoorway,
  listenHost = '127.0.0.1'
): Promise<number> {
  const answer = await sendDocument(layout, 'apply-state', {
    listen_password: MACHINE_GATEWAY_PASSWORD,
    gateway_listen_host: listenHost,
    restart_gateway: '1',
  });
  const address = doorway.agentListenerAddress();
  if (answer.outcome !== 'MNGR_LATCHKEY_OUTCOME=DONE' || address === null) {
    throw new Error(`The machine serves no agent: ${answer.explanation.join(' ')}`);
  }
  return address.port;
}

/** A machine whose doorway serves agents, as a test of its agent side reaches it. */
export interface AgentServingMachine {
  readonly layout: MachineLayout;
  readonly doorway: RunningDoorway;
  readonly logger: RecordingLogger;
  /** The port agents reach the doorway on. */
  readonly agentPort: number;
  /** Send a request as an agent in the machine's container does: to the agent listener, with the gateway's password. */
  asAgent(
    method: string,
    path: string,
    body?: unknown,
    headers?: Readonly<Record<string, string>>
  ): Promise<HttpAnswer>;
  operate: SendOperation;
}

/**
 * Start a machine whose doorway serves agents, under the policy it gives a
 * machine that has none. `prepare` runs once the machine's directory is there
 * and before its doorway starts, and `curlPath` is the program its latchkey
 * runs for curl.
 */
export async function startAgentServingMachine(
  prepare?: (layout: MachineLayout) => void,
  curlPath: string = writeStandInCurl(200)
): Promise<AgentServingMachine> {
  const bare = makeMachineLayout();
  const layout: MachineLayout = {
    ...bare,
    configuration: { ...bare.configuration, latchkeyVariables: { LATCHKEY_CURL: curlPath } },
  };
  prepare?.(layout);
  const logger = createRecordingLogger();
  const doorway = await startMachine(layout, logger);
  const agentPort = await provisionMachine(layout, doorway);
  return {
    layout,
    doorway,
    logger,
    agentPort,
    asAgent: (method, path, body, headers = {}) =>
      requestOverTcp('127.0.0.1', agentPort, {
        method,
        path,
        headers: { [GATEWAY_PASSWORD_HEADER_NAME]: MACHINE_GATEWAY_PASSWORD, ...headers },
        body: body === undefined ? undefined : typeof body === 'string' ? body : JSON.stringify(body),
      }),
    operate: (operationPath, body) => sendOperation(layout.configuration.ownerSocketPath, operationPath, body),
  };
}

export interface ReceivedByDesktop {
  readonly method: string | undefined;
  readonly target: string | undefined;
  readonly password: string | undefined;
  readonly token: string | undefined;
  readonly body: string;
}

export interface StandInDesktop {
  readonly port: number;
  /** Every request the desktop was sent, in the order they arrived. */
  readonly received: readonly ReceivedByDesktop[];
  /** Resolves once the desktop was sent `count` requests. */
  waitForRequests(count: number): Promise<void>;
}

/**
 * A server that stands in for the gateway of one of the user's desktops, at
 * the far end of its tunnel to a machine: it notes every request, and answers
 * each with `status` unless it is told to answer none. Closed when the test
 * ends.
 */
export async function startStandInDesktop(
  options: { readonly status?: number; readonly isAnswering?: boolean } = {}
): Promise<StandInDesktop> {
  const received: ReceivedByDesktop[] = [];
  const waiters: (() => void)[] = [];
  const server = closeAfterTest(
    http.createServer((request, response) => {
      const chunks: Buffer[] = [];
      request.on('data', (chunk: Buffer) => chunks.push(chunk));
      request.once('end', () => {
        received.push({
          method: request.method,
          target: request.url,
          password: request.headers[GATEWAY_PASSWORD_HEADER_NAME.toLowerCase()]?.toString(),
          token: request.headers[GATEWAY_TOKEN_HEADER_NAME.toLowerCase()]?.toString(),
          body: Buffer.concat(chunks).toString('utf-8'),
        });
        waiters.splice(0).forEach((wake) => {
          wake();
        });
        if (options.isAnswering ?? true) {
          response.writeHead(options.status ?? 204).end();
        }
      });
    })
  );
  const port = await listenOnLoopback(server);
  return {
    port,
    received,
    waitForRequests: async (count) => {
      while (received.length < count) {
        await new Promise<void>((resolve) => {
          waiters.push(resolve);
        });
      }
    },
  };
}

/** The key a machine's doorway keeps its credential store under. */
export function readMachineKey(layout: MachineLayout): string {
  return readFileSync(join(layout.latchkeyDirectory, 'machine_encryption_key'), 'utf-8').trim();
}

/**
 * A program that stands in for curl, which latchkey runs to ask a service
 * whether an account works: it answers every request with `statusCode`, after
 * `delaySeconds`. Returns the path latchkey is pointed at with `LATCHKEY_CURL`.
 */
export function writeStandInCurl(statusCode: number, delaySeconds = 0): string {
  const path = join(makeTemporaryDirectory(), 'curl');
  writeFileSync(path, `#!/bin/sh\nsleep ${String(delaySeconds)}\nprintf '{"ok":true}\\n${String(statusCode)}'\n`);
  chmodSync(path, 0o755);
  return path;
}

/**
 * How a stand-in for curl, as the gateway runs it to send an agent's request
 * to a service, begins: it reads the request's body, and sets `headers` to
 * the file the response's head goes to. Latchkey hands curl its arguments in
 * a config file, so that file is read from the `-D` line of it.
 */
const STAND_IN_SERVICE_CURL_OPENING =
  '#!/bin/sh\n' +
  // The gateway hands a request's body over on the standard input.
  'cat > /dev/null\n' +
  'while [ "$#" -gt 1 ]; do\n' +
  '  if [ "$1" = "--config" ]; then config="$2"; fi\n' +
  '  shift\n' +
  'done\n' +
  `headers=$(sed -n 's/^-D "\\(.*\\)"$/\\1/p' "$config")\n`;

/**
 * A program that stands in for curl as the gateway runs it to send an
 * agent's request to a service: it answers every request with a 200 and a
 * JSON body.
 */
export function writeStandInServiceCurl(): string {
  const path = join(makeTemporaryDirectory(), 'curl');
  writeFileSync(
    path,
    STAND_IN_SERVICE_CURL_OPENING +
      `printf 'HTTP/1.1 200 OK\\r\\ncontent-type: application/json\\r\\n\\r\\n' > "$headers"\n` +
      `printf '{"ok":true}'\n`
  );
  chmodSync(path, 0o755);
  return path;
}

/**
 * A stand-in for curl, as the gateway runs it to send an agent's request to a
 * service, whose response arrives in two parts: it writes the response's
 * head and `firstPart`, waits for the file at `gatePath`, and then writes
 * `secondPart` and exits with `exitCode`.
 */
export function writeTwoPartStandInServiceCurl(
  gatePath: string,
  firstPart: string,
  secondPart: string,
  exitCode = 0
): string {
  const path = join(makeTemporaryDirectory(), 'curl');
  writeFileSync(
    path,
    STAND_IN_SERVICE_CURL_OPENING +
      `printf 'HTTP/1.1 200 OK\\r\\ncontent-type: text/plain\\r\\n\\r\\n' > "$headers"\n` +
      `printf '%s' '${firstPart}'\n` +
      `${shellWaitFor(gatePath)}\n` +
      `printf '%s' '${secondPart}'\n` +
      `exit ${String(exitCode)}\n`
  );
  chmodSync(path, 0o755);
  return path;
}

/**
 * A stand-in for curl that answers nothing until the file at `gatePath` is
 * there, and then answers every request with `statusCode`. A test holds an
 * account's check with it for as long as it leaves the file unwritten. It
 * stops waiting by itself after a while, so a test that fails before it
 * writes the file leaves no process behind.
 */
export function writeGatedStandInCurl(statusCode: number, gatePath: string): string {
  const path = join(makeTemporaryDirectory(), 'curl');
  writeFileSync(
    path,
    '#!/bin/sh\n' +
      'waits=0\n' +
      `while [ ! -e '${gatePath}' ] && [ "$waits" -lt 600 ]; do sleep 0.05; waits=$((waits + 1)); done\n` +
      `printf '{"ok":true}\\n${String(statusCode)}'\n`
  );
  chmodSync(path, 0o755);
  return path;
}

/**
 * Install a stand-in for a latchkey plugin into a latchkey directory: a
 * plugin of that name which adds one service of the same name. With
 * `isCheckBroken` the service fails, in a way latchkey has no word for,
 * whenever it is asked whether an account works.
 */
export function installStandInPlugin(
  latchkeyDirectory: string,
  pluginName: string,
  displayName: string,
  options: { readonly isCheckBroken?: boolean } = {}
): void {
  const pluginDirectory = join(latchkeyDirectory, 'plugins', pluginName);
  mkdirSync(pluginDirectory, { recursive: true, mode: 0o700 });
  writeFileSync(
    join(pluginDirectory, 'package.json'),
    JSON.stringify({ name: `latchkey-${pluginName}`, type: 'module', main: 'index.js' })
  );
  writeFileSync(
    join(pluginDirectory, 'index.js'),
    readFileSync(STAND_IN_PLUGIN_TEMPLATE_PATH, 'utf-8')
      .replaceAll('__SERVICE_NAME__', pluginName)
      .replaceAll('__DISPLAY_NAME__', displayName)
      .replaceAll('__IS_CHECK_BROKEN__', String(options.isCheckBroken ?? false))
  );
}

/**
 * Have every latchkey command over a directory wait, from now until the
 * function this answers is called: the commands load the stand-in plugin of
 * that name, which waits. An operation that runs one is then held in the
 * middle of being carried out.
 */
export function holdLatchkeyCommands(latchkeyDirectory: string, pluginName: string): () => void {
  const holdPath = join(latchkeyDirectory, 'plugins', pluginName, 'hold');
  writeFileSync(holdPath, '');
  return () => {
    rmSync(holdPath, { force: true });
  };
}

/** Run one latchkey command over a directory and its key, as a test's own doing, and fail the test when it fails. */
export async function runLatchkey(
  directory: string,
  encryptionKey: string,
  commandArguments: readonly string[]
): Promise<CliResult> {
  const result = await runCli(commandArguments, {
    env: { LATCHKEY_DIRECTORY: directory, LATCHKEY_ENCRYPTION_KEY: encryptionKey, LATCHKEY_DISABLE_COUNTING: '1' },
  });
  if (result.exitCode !== 0) {
    throw new Error(`latchkey ${commandArguments.join(' ')} failed: ${result.stderr || result.stdout}`);
  }
  return result;
}

/** Store a bearer token for one account of a service in a directory's credential store. */
export async function storeBearerToken(
  directory: string,
  encryptionKey: string,
  serviceName: string,
  account: string,
  token: string
): Promise<void> {
  await runLatchkey(directory, encryptionKey, [
    'auth',
    'set',
    serviceName,
    '-H',
    `Authorization: Bearer ${token}`,
    '--account',
    account,
  ]);
}

/** The accounts of a service a directory's credential store holds, sorted. */
export async function listStoredAccounts(
  directory: string,
  encryptionKey: string,
  serviceName: string
): Promise<readonly string[]> {
  const listed = await runLatchkey(directory, encryptionKey, ['auth', 'list', '--offline']);
  const accountsByService = JSON.parse(listed.stdout) as Record<string, Record<string, unknown> | undefined>;
  return Object.keys(accountsByService[serviceName] ?? {}).sort();
}

/** A token that has a gateway over the directory hold one request to the permissions file named. */
export async function mintPermissionsToken(
  directory: string,
  encryptionKey: string,
  permissionsPath: string
): Promise<string> {
  const minted = await runLatchkey(directory, encryptionKey, ['gateway', 'create-jwt', permissionsPath]);
  return minted.stdout.trim();
}

/** A host the user's computer keeps a policy for. */
export interface KnownHost {
  readonly hostId: string;
  readonly policyPath: string;
  /** The token a caller held to this host's policy presents. */
  readonly token: string;
}

/** Give the computer a policy for one host, stamped as this build writes it. */
export async function addDesktopHost(
  layout: DesktopLayout,
  hostId: string,
  policy: JsonObject = agentBaselinePolicy()
): Promise<KnownHost> {
  const hostDirectory = join(layout.configuration.hostsDirectory, hostId);
  mkdirSync(hostDirectory, { recursive: true });
  const policyPath = join(hostDirectory, 'latchkey_permissions.json');
  writeFileSync(policyPath, JSON.stringify(policy));
  writeFileSync(join(hostDirectory, 'permissions-format-version'), '1\n');
  const { latchkeyDirectory, encryptionKey } = layout.configuration;
  return { hostId, policyPath, token: await mintPermissionsToken(latchkeyDirectory, encryptionKey, policyPath) };
}

/** The encrypted file that holds `text` under a latchkey key, as base64: how a browser state travels. */
export function sealUnderKey(key: string, text: string): string {
  const path = join(makeTemporaryDirectory(), 'sealed.enc');
  new EncryptedStorage(key).writeFile(path, text);
  return readFileSync(path).toString('base64');
}

/** The text an encrypted file, given as base64, holds under a latchkey key. */
export function openUnderKey(key: string, sealed: string): string {
  const path = join(makeTemporaryDirectory(), 'sealed.enc');
  writeFileSync(path, Buffer.from(sealed, 'base64'));
  const text = new EncryptedStorage(key).readFile(path);
  if (text === null) {
    throw new Error('The file that was just written is not there.');
  }
  return text;
}

export function writeMachineFile(layout: MachineLayout, name: string, content: string | Buffer): void {
  const path = join(layout.latchkeyDirectory, name);
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, content, { mode: 0o600 });
}

/** The text of a document that carries `entries`, as a desktop writes it. */
export function documentTextOf(entries: Readonly<Record<string, string | Buffer>>): string {
  return Object.entries(entries)
    .map(([key, value]) => `${key} ${Buffer.from(value).toString('base64')}`)
    .join('\n');
}

export interface ParsedAnswer {
  readonly outcome: string;
  readonly answers: ReadonlyMap<string, string>;
  /** The lines that are neither an answer nor the outcome. */
  readonly explanation: readonly string[];
}

export function parseAnswer(body: string): ParsedAnswer {
  const lines = body.split('\n').filter((line) => line !== '');
  const outcome = lines.at(-1) ?? '';
  const answers = new Map<string, string>();
  const explanation: string[] = [];
  for (const line of lines.slice(0, -1)) {
    if (line.startsWith('MNGR_LATCHKEY_')) {
      const answer = line.slice('MNGR_LATCHKEY_'.length);
      const separatorIndex = answer.indexOf('=');
      const name = separatorIndex === -1 ? answer : answer.slice(0, separatorIndex);
      const encoded = separatorIndex === -1 ? '' : answer.slice(separatorIndex + 1);
      answers.set(name, Buffer.from(encoded, 'base64').toString('utf-8'));
    } else {
      explanation.push(line);
    }
  }
  return { outcome, answers, explanation };
}

export interface HttpAnswer {
  readonly status: number;
  readonly headers: http.IncomingHttpHeaders;
  readonly body: string;
}

interface RequestOptions {
  readonly method: string;
  readonly path: string;
  readonly headers?: Readonly<Record<string, string>>;
  readonly body?: string;
}

function send(target: http.RequestOptions, options: RequestOptions): Promise<HttpAnswer> {
  return new Promise((resolve, reject) => {
    const request = http.request(
      // A connection of its own for each request: one kept from an earlier
      // request would be to a doorway the test has stopped since.
      { ...target, agent: false, method: options.method, path: options.path, headers: options.headers },
      (response) => {
        const chunks: Buffer[] = [];
        response.on('data', (chunk: Buffer) => chunks.push(chunk));
        response.once('end', () => {
          resolve({
            status: response.statusCode ?? 0,
            headers: response.headers,
            body: Buffer.concat(chunks).toString('utf-8'),
          });
        });
        response.once('error', reject);
      }
    );
    request.once('error', reject);
    request.end(options.body);
  });
}

export interface OpenedStream {
  readonly status: number;
  /** Whether the response then ended whole, as opposed to being cut off. */
  readonly ended: Promise<boolean>;
}

/**
 * Open a response that stays open: resolves once its headers arrived, with a
 * promise of how it ended. `onData` is handed each piece of the body as it
 * arrives, and without it the body is read and dropped.
 */
export function openStreamOverTcp(
  host: string,
  port: number,
  options: RequestOptions,
  onData?: (chunk: string) => void
): Promise<OpenedStream> {
  return new Promise((resolve, reject) => {
    const request = http.request(
      { host, port, method: options.method, path: options.path, headers: options.headers },
      (response) => {
        const ended = new Promise<boolean>((resolveEnded) => {
          if (onData === undefined) {
            response.resume();
          } else {
            response.setEncoding('utf-8');
            response.on('data', onData);
          }
          response.once('close', () => {
            resolveEnded(response.complete);
          });
        });
        resolve({ status: response.statusCode ?? 0, ended });
      }
    );
    request.once('error', reject);
    request.end(options.body);
  });
}

export function requestOverSocket(socketPath: string, options: RequestOptions): Promise<HttpAnswer> {
  return send({ socketPath }, options);
}

export function requestOverTcp(host: string, port: number, options: RequestOptions): Promise<HttpAnswer> {
  return send({ host, port }, options);
}

/** Send one document to a machine's doorway and return the parsed answer. */
export async function sendDocument(
  layout: MachineLayout,
  name: string,
  entries: Readonly<Record<string, string | Buffer>>
): Promise<ParsedAnswer> {
  const answer = await requestOverSocket(layout.configuration.ownerSocketPath, {
    method: 'POST',
    path: `/doorway/v1/legacy/${name}`,
    body: documentTextOf(entries),
  });
  if (answer.status !== 200) {
    throw new Error(`The document ${name} was answered ${String(answer.status)}: ${answer.body}`);
  }
  return parseAnswer(answer.body);
}

export interface OperationAnswer {
  readonly status: number;
  readonly body: unknown;
}

/**
 * Send one owner operation: its path after `/doorway/v1/`, with `GET` when it
 * has no body and `POST` when it has one.
 */
export async function sendOperation(
  ownerSocketPath: string,
  operationPath: string,
  body?: unknown,
  headers?: Readonly<Record<string, string>>
): Promise<OperationAnswer> {
  const answer = await requestOverSocket(ownerSocketPath, {
    method: body === undefined ? 'GET' : 'POST',
    path: `/doorway/v1/${operationPath}`,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return { status: answer.status, body: JSON.parse(answer.body) as unknown };
}
