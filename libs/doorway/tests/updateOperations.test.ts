import { existsSync, mkdirSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { readMachineConfiguration } from '../src/configuration.js';
import { createSystemctlUpdaterUnit, UpdaterUnitError } from '../src/machine/updaterUnits.js';
import { OPERATION_NAMES, type MachineUpdate } from '../src/operations/types.js';
import { agentBaselinePolicy, MACHINE_UPDATE_PERMISSION } from '../src/policy/baseline.js';
import type { JsonObject } from '../src/policy/json.js';
import { machineSeedPolicy } from '../src/policy/machinePolicy.js';
import { SIGNED_OPERATION_PATHS } from '../src/signed/types.js';
import type { DoorwayStatus } from '../src/status.js';
import {
  createRecordingLogger,
  DESKTOP_GATEWAY_PASSWORD,
  GATEWAY_PASSWORD_HEADER_NAME,
  GATEWAY_TOKEN_HEADER_NAME,
  MACHINE_ENVIRONMENT,
  makeDesktopLayout,
  makeMachineLayout,
  makeTemporaryDirectory,
  mintPermissionsToken,
  provisionMachine,
  requestOverTcp,
  sendDocument,
  sendOperation,
  setDesktopExtensionEnvironmentForTest,
  shellWaitFor,
  startAgentServingMachine,
  startDesktop,
  startMachine,
  writeMachineFile,
  writeStandInSystemctl,
  type HttpAnswer,
  type MachineLayout,
  type OperationAnswer,
  type RecordingLogger,
  type StandInSystemctl,
  type UpdaterRunFile,
  type UpdaterStateFile,
} from './support.js';

/**
 * The update of a machine's own doorway: what an agent in the workspace
 * reads and starts on the agent listener, over a stand-in for systemctl, what
 * the owner reads, and the health line. The updater's own files are written
 * by the test, as the updater would have left them.
 */

const UPDATE_PATH = '/machine/update';
const RUN_CALL = 'start --no-block imbue-doorway-update.service';
const MINUTE_MILLISECONDS = 60_000;

function stateFile(overrides: Partial<UpdaterStateFile> = {}): UpdaterStateFile {
  return { installed_version: '0.0.0+vectors', activity: 'IDLE', last_run: null, ...overrides };
}

function runFile(overrides: Partial<UpdaterRunFile> = {}): UpdaterRunFile {
  return {
    target_version: '0.3.0',
    from_version: '0.0.0+vectors',
    channel: 'stable',
    started_at: new Date().toISOString(),
    finished_at: null,
    outcome: null,
    reason: null,
    is_way_back_kept: true,
    ...overrides,
  };
}

/** The time `minutes` before now, as the updater writes one. */
function minutesAgo(minutes: number): string {
  return new Date(Date.now() - minutes * MINUTE_MILLISECONDS).toISOString();
}

/** What the agent side answered: its status, and its body as the JSON it is, or null for a body that is none. */
interface AgentAnswer {
  readonly status: number;
  readonly body: unknown;
}

function agentAnswerOf(answer: HttpAnswer): AgentAnswer {
  return { status: answer.status, body: answer.body === '' ? null : (JSON.parse(answer.body) as unknown) };
}

interface UpdatingMachine {
  readonly layout: MachineLayout;
  readonly logger: RecordingLogger;
  readonly systemctl: StandInSystemctl;
  readonly statePath: string;
  readonly unfinishedPath: string;
  readonly logPath: string;
  readonly runRequestPath: string;
  /** The port agents reach the doorway on. */
  readonly agentPort: number;
  /** Send a request as an agent in the machine's container does: to the agent listener, with the gateway's password. */
  asAgent(method: string, path: string, body?: unknown, headers?: Readonly<Record<string, string>>): Promise<AgentAnswer>;
  /** Ask for an update as the agent that updates the workspace does. */
  start(body: unknown): Promise<AgentAnswer>;
  /** Read the update as an agent does. */
  read(): Promise<MachineUpdate>;
  operate(operationPath: string, body?: unknown): Promise<OperationAnswer>;
  writeState(state: UpdaterStateFile): void;
  /** Leave the updater's mark of a run that has started and recorded no outcome, as written `minutes` ago. */
  markUnfinished(minutes?: number): void;
}

interface UpdatingMachineOptions {
  /** What the stand-in for systemctl does once it has noted what it was run with. */
  readonly script?: string;
  /** Whether a stand-in for systemctl is where the doorway looks for it. */
  readonly isSystemctlInstalled?: boolean;
  /** Runs once the machine's directory is there and before its doorway starts. */
  readonly prepare?: (layout: MachineLayout) => void;
}

/** A machine whose doorway serves agents, over an updater's directories of the test's own. */
async function startUpdatingMachine(options: UpdatingMachineOptions = {}): Promise<UpdatingMachine> {
  let systemctl: StandInSystemctl = { readCalls: () => [] };
  const { layout, logger, agentPort, asAgent: send, operate } = await startAgentServingMachine((made) => {
    // The package creates the updater's directory when it is installed.
    mkdirSync(made.configuration.updateStateDirectory, { recursive: true, mode: 0o700 });
    if (options.isSystemctlInstalled ?? true) {
      systemctl = writeStandInSystemctl(made.configuration.systemctlPath, options.script ?? '');
    }
    options.prepare?.(made);
  });
  const { updateStateDirectory, updateRequestDirectory } = layout.configuration;
  const statePath = join(updateStateDirectory, 'state.json');
  const unfinishedPath = join(updateStateDirectory, 'unfinished');
  const asAgent: UpdatingMachine['asAgent'] = async (method, path, body, headers) =>
    agentAnswerOf(await send(method, path, body, headers));
  return {
    layout,
    logger,
    systemctl,
    statePath,
    unfinishedPath,
    logPath: join(updateStateDirectory, 'last.log'),
    runRequestPath: join(updateRequestDirectory, 'request.env'),
    agentPort,
    asAgent,
    start: (body) => asAgent('POST', UPDATE_PATH, body),
    read: async () => {
      const answer = await asAgent('GET', UPDATE_PATH);
      expect(answer.status, JSON.stringify(answer.body)).toBe(200);
      return answer.body as MachineUpdate;
    },
    operate,
    writeState: (state) => {
      writeFileSync(statePath, JSON.stringify(state));
    },
    markUnfinished: (minutes = 0) => {
      writeFileSync(unfinishedPath, 'DOORWAY_UPDATE_CHANNEL=stable\nDOORWAY_UPDATE_VERSION=0.3.0\n');
      // By the clock the doorway reads, which a test may have set.
      const writtenAt = new Date(Date.now() - minutes * MINUTE_MILLISECONDS);
      utimesSync(unfinishedPath, writtenAt, writtenAt);
    },
  };
}

/** The policy a machine is seeded with, as one from before the update's route: without the permission for it. */
function seedPolicyWithoutUpdatePermission(): JsonObject {
  const seed = machineSeedPolicy();
  const rules = (seed['rules'] as Record<string, string[]>[]).map((rule) =>
    'latchkey-self' in rule
      ? { 'latchkey-self': (rule['latchkey-self'] ?? []).filter((name) => name !== MACHINE_UPDATE_PERMISSION) }
      : rule
  );
  return { ...seed, rules };
}

function updateOf(answer: AgentAnswer): MachineUpdate {
  expect(answer.status, JSON.stringify(answer.body)).toBe(200);
  return answer.body as MachineUpdate;
}

function modeOf(path: string): number {
  return statSync(path).mode & 0o777;
}

/** That a start left the machine as it was: nothing where the updater's unit reads, and no unit started. */
function expectNothingStarted(machine: UpdatingMachine): void {
  expect(existsSync(dirname(machine.runRequestPath))).toBe(false);
  expect(machine.systemctl.readCalls()).toEqual([]);
}

afterEach(() => {
  vi.useRealTimers();
});

describe('the configuration of a machine’s doorway', () => {
  it('names where the updater’s files are, where the health line goes, and the systemctl its unit is started with', () => {
    expect(readMachineConfiguration(MACHINE_ENVIRONMENT)).toMatchObject({
      updateStateDirectory: '/var/lib/imbue-doorway/update',
      updateRequestDirectory: '/run/imbue-doorway-update',
      healthFilePath: '/run/imbue-doorway/health',
      systemctlPath: '/usr/bin/systemctl',
    });
  });

  it.each([
    ['DOORWAY_UPDATE_STATE_DIRECTORY', undefined, 'DOORWAY_UPDATE_STATE_DIRECTORY'],
    ['DOORWAY_UPDATE_STATE_DIRECTORY', 'update', 'absolute path'],
    ['DOORWAY_UPDATE_REQUEST_DIRECTORY', undefined, 'DOORWAY_UPDATE_REQUEST_DIRECTORY'],
    ['DOORWAY_UPDATE_REQUEST_DIRECTORY', 'requests', 'absolute path'],
    ['DOORWAY_HEALTH_FILE', undefined, 'DOORWAY_HEALTH_FILE'],
    ['DOORWAY_HEALTH_FILE', 'health', 'absolute path'],
    ['DOORWAY_SYSTEMCTL_PATH', undefined, 'DOORWAY_SYSTEMCTL_PATH'],
    ['DOORWAY_SYSTEMCTL_PATH', 'systemctl', 'absolute path'],
  ])('is refused when %s is %j', (name, value, message) => {
    expect(() => readMachineConfiguration({ ...MACHINE_ENVIRONMENT, [name]: value })).toThrow(message);
  });
});

describe('the owner side of a machine’s doorway', () => {
  it('names the read of its update among its operations, and no other of an update, with the version of its package', async () => {
    const machine = await startUpdatingMachine();

    const status = (await machine.operate('status')).body as DoorwayStatus;

    expect(status.operations.filter((name) => name.startsWith('update'))).toEqual(['update']);
    expect(OPERATION_NAMES.filter((name) => name.startsWith('update'))).toEqual(['update']);
    expect(status.package_version).toBe(machine.layout.configuration.packageVersion);
    expect(status.package_version).toBe((await machine.read()).installed_version);
  });

  it('answers the update as the agent side answers it, from the updater’s files', async () => {
    const machine = await startUpdatingMachine();
    machine.writeState(
      stateFile({
        last_run: runFile({
          started_at: '2026-11-30T09:00:00Z',
          finished_at: '2026-11-30T09:01:10Z',
          outcome: 'ROLLED_BACK',
          reason: 'NOT_SERVING_AFTER_INSTALL',
        }),
      })
    );
    writeFileSync(machine.logPath, 'The previous package is put back.\n');

    const answer = await machine.operate('update');

    expect(answer).toEqual({ status: 200, body: await machine.read() });
    expect(answer.body).toMatchObject({
      installed_version: '0.0.0+vectors',
      activity: 'IDLE',
      last_run: { outcome: 'ROLLED_BACK', log_tail: 'The previous package is put back.\n' },
    });
    expectNothingStarted(machine);
  });

  it('is read with GET alone', async () => {
    const machine = await startUpdatingMachine();

    const posted = await machine.operate('update', { channel: 'stable', version: '0.3.0' });

    expect(posted).toMatchObject({ status: 400, body: { code: 'BAD_REQUEST' } });
    expectNothingStarted(machine);
  });

  it.each(['update/start', 'update/run'])('serves nothing at %s, and starts no update', async (path) => {
    const machine = await startUpdatingMachine();

    const answer = await machine.operate(path, { channel: 'stable', version: '0.3.0' });

    expect(answer).toMatchObject({ status: 404, body: { code: 'NOT_FOUND' } });
    expectNothingStarted(machine);
  });

  it('has its signed listener carry the read of the update, and no other path of one', () => {
    expect(SIGNED_OPERATION_PATHS.filter((path) => path.includes('update'))).toEqual(['/doorway/v1/update']);
  });
});

describe('the doorway of a computer, which the app ships', () => {
  beforeEach(() => {
    setDesktopExtensionEnvironmentForTest();
  });

  it('names no operation of an update and no package, and serves nothing at the owner’s read', async () => {
    const layout = await makeDesktopLayout();
    const doorway = await startDesktop(layout.configuration);
    const operate = (operationPath: string, body?: unknown): Promise<OperationAnswer> =>
      sendOperation(doorway.ownerSocketPath(), operationPath, body);

    const status = (await operate('status')).body as DoorwayStatus;
    const read = await operate('update');

    expect(status.operations.filter((name) => name.startsWith('update'))).toEqual([]);
    expect(status.package_version).toBeNull();
    expect(read).toMatchObject({ status: 404, body: { code: 'NOT_FOUND' } });
  });

  it('serves no update on its agent side: an agent of a workspace is refused by its policy, and the app meets no route', async () => {
    const layout = await makeDesktopLayout();
    const { latchkeyDirectory, encryptionKey, hostsDirectory } = layout.configuration;
    const hostDirectory = join(hostsDirectory, 'host-local-1');
    mkdirSync(hostDirectory, { recursive: true });
    const policyPath = join(hostDirectory, 'latchkey_permissions.json');
    writeFileSync(policyPath, JSON.stringify(agentBaselinePolicy()));
    const workspaceToken = await mintPermissionsToken(latchkeyDirectory, encryptionKey, policyPath);
    const doorway = await startDesktop(layout.configuration);
    const port = doorway.agentListenerAddress()?.port ?? 0;
    const asCaller = async (token: string, method: string): Promise<AgentAnswer> =>
      agentAnswerOf(
        await requestOverTcp('127.0.0.1', port, {
          method,
          path: UPDATE_PATH,
          headers: { [GATEWAY_PASSWORD_HEADER_NAME]: DESKTOP_GATEWAY_PASSWORD, [GATEWAY_TOKEN_HEADER_NAME]: token },
          body: method === 'POST' ? JSON.stringify({ channel: 'stable', version: '0.3.0' }) : undefined,
        })
      );

    const read = await asCaller(workspaceToken, 'GET');
    const start = await asCaller(workspaceToken, 'POST');
    const readByTheApp = await asCaller(layout.adminToken, 'GET');

    // The gateway holds a request to its caller's policy before any route is looked for, and the policy of a
    // workspace on this computer names no such route.
    expect(read).toEqual({ status: 403, body: { error: expect.any(String) as string, latchkeyError: true } });
    expect(start).toEqual(read);
    expect(readByTheApp).toEqual({ status: 404, body: null });
  });
});

describe('the read of a machine’s update, on its agent side', () => {
  it('answers a machine that never ran an update with the version it runs and no run, and reaches for no unit', async () => {
    const machine = await startUpdatingMachine();

    const update = await machine.read();

    expect(update).toEqual({ installed_version: '0.0.0+vectors', activity: 'IDLE', last_run: null });
    expectNothingStarted(machine);
  });

  it('answers what the last run came to, with the end of what the run printed', async () => {
    const machine = await startUpdatingMachine();
    const lastRun = runFile({
      started_at: '2026-11-30T09:00:00Z',
      finished_at: '2026-11-30T09:01:10Z',
      outcome: 'ROLLED_BACK',
      reason: 'NOT_SERVING_AFTER_INSTALL',
    });
    machine.writeState(stateFile({ last_run: lastRun }));
    writeFileSync(machine.logPath, 'Setting up imbue-doorway (0.3.0) ...\nThe previous package is put back.\n');

    const update = await machine.read();

    expect(update).toEqual({
      installed_version: '0.0.0+vectors',
      activity: 'IDLE',
      last_run: {
        ...lastRun,
        log_tail: 'Setting up imbue-doorway (0.3.0) ...\nThe previous package is put back.\n',
      },
    });
  });

  it('answers the version of its own package as installed, whatever the updater’s state says', async () => {
    const machine = await startUpdatingMachine();
    machine.writeState(stateFile({ installed_version: '0.0.0+older' }));

    expect((await machine.read()).installed_version).toBe('0.0.0+vectors');
  });

  it('answers the end of a long log alone: at most 8 KB of it, cut at a character', async () => {
    const machine = await startUpdatingMachine();
    machine.writeState(stateFile({ last_run: runFile({ finished_at: minutesAgo(1), outcome: 'UPDATED' }) }));
    // Each character is three bytes, and the line before them puts the cut inside one.
    const log = `x\n${'€'.repeat(4000)}\nthe last line\n`;
    writeFileSync(machine.logPath, log);

    const logTail = (await machine.read()).last_run?.log_tail ?? '';

    expect(log.endsWith(logTail)).toBe(true);
    expect(logTail.endsWith('\nthe last line\n')).toBe(true);
    expect(logTail.startsWith('€')).toBe(true);
    expect(Buffer.byteLength(logTail, 'utf-8')).toBeLessThanOrEqual(8 * 1024);
    expect(Buffer.byteLength(logTail, 'utf-8')).toBeGreaterThan(8 * 1024 - 3);
  });

  it('answers a run with no log as one that printed nothing', async () => {
    const machine = await startUpdatingMachine();
    machine.writeState(stateFile({ last_run: runFile({ finished_at: minutesAgo(1), outcome: 'FAILED' }) }));

    expect((await machine.read()).last_run?.log_tail).toBe('');
  });

  it.each(['DOWNLOADING', 'INSTALLING', 'VERIFYING', 'ROLLING_BACK'])(
    'answers %s as what the machine is doing while the mark of an unfinished run is there, and as idle once it is gone',
    async (activity) => {
      const machine = await startUpdatingMachine();
      machine.writeState(stateFile({ activity, last_run: runFile({ started_at: minutesAgo(1) }) }));
      machine.markUnfinished();

      const underWay = await machine.read();
      rmSync(machine.unfinishedPath);
      const afterwards = await machine.read();

      expect(underWay.activity).toBe(activity);
      expect(afterwards.activity).toBe('IDLE');
      expect(afterwards.last_run).toEqual(underWay.last_run);
    }
  );

  it('answers a run that is unfinished more than ten minutes after it started as stalled, and one short of that as under way', async () => {
    const machine = await startUpdatingMachine();

    machine.markUnfinished(9);
    machine.writeState(stateFile({ activity: 'INSTALLING', last_run: runFile({ started_at: minutesAgo(9) }) }));
    const short = await machine.read();
    machine.markUnfinished(11);
    machine.writeState(stateFile({ activity: 'INSTALLING', last_run: runFile({ started_at: minutesAgo(11) }) }));
    const long = await machine.read();

    expect(short.activity).toBe('INSTALLING');
    expect(long.activity).toBe('STALLED');
    expect(long.last_run?.outcome).toBeNull();
  });

  it('answers a run the updater took up again less than ten minutes ago as under way, however long ago it started', async () => {
    const machine = await startUpdatingMachine();
    machine.writeState(stateFile({ activity: 'INSTALLING', last_run: runFile({ started_at: minutesAgo(90) }) }));

    // The updater writes its mark again when it takes a run up, as after a boot, and keeps when the run started.
    machine.markUnfinished(9);
    const takenUp = await machine.read();
    machine.markUnfinished(11);
    const leftAlone = await machine.read();

    expect(takenUp.activity).toBe('INSTALLING');
    expect(leftAlone.activity).toBe('STALLED');
  });

  it('answers an unfinished run the state names no start of as stalled once its mark is ten minutes old', async () => {
    const machine = await startUpdatingMachine();

    machine.markUnfinished(9);
    const unnamedAndNew = await machine.read();
    machine.markUnfinished(11);
    const unnamedAndOld = await machine.read();
    machine.writeState(stateFile({ activity: 'INSTALLING', last_run: runFile({ started_at: 'some time ago' }) }));
    const unreadableAndOld = await machine.read();
    machine.markUnfinished(9);
    const unreadableAndNew = await machine.read();

    expect(unnamedAndNew.activity).toBe('IDLE');
    expect(unnamedAndOld.activity).toBe('STALLED');
    expect(unreadableAndOld.activity).toBe('STALLED');
    expect(unreadableAndNew.activity).toBe('INSTALLING');
  });

  it('answers a run whose outcome the state records as ended, whatever mark an updater did not live to remove', async () => {
    const machine = await startUpdatingMachine();
    const endedRun = runFile({ started_at: minutesAgo(30), finished_at: minutesAgo(29), outcome: 'ROLLED_BACK' });
    machine.writeState(stateFile({ last_run: endedRun }));
    machine.markUnfinished(29);

    const read = await machine.read();
    const answer = await machine.start({ channel: 'stable', version: '0.4.0' });

    expect(read).toMatchObject({ activity: 'IDLE', last_run: { outcome: 'ROLLED_BACK' } });
    // No run is under way, so one for another version is started.
    expect(updateOf(answer)).toMatchObject({ activity: 'DOWNLOADING', last_run: { target_version: '0.4.0' } });
    expect(machine.systemctl.readCalls()).toEqual([RUN_CALL]);
  });

  it.each([
    ['is not JSON', '{"installed_version": "0.2.0", '],
    ['is JSON and no object', '["IDLE"]'],
    ['lacks a member', JSON.stringify({ ...stateFile(), activity: undefined })],
    ['holds a member of another kind', JSON.stringify({ ...stateFile(), activity: 3 })],
    ['holds a run that lacks a member', JSON.stringify(stateFile({ last_run: { ...runFile(), started_at: undefined } as never }))],
  ])('answers a state file that %s as a machine that never ran an update, and says so in its log once', async (_name, text) => {
    const machine = await startUpdatingMachine();
    writeFileSync(machine.statePath, text);

    const first = await machine.read();
    const second = await machine.read();

    expect(first).toEqual({ installed_version: '0.0.0+vectors', activity: 'IDLE', last_run: null });
    expect(second).toEqual(first);
    const warnings = machine.logger.lines.filter((line) => line.includes(machine.statePath));
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toMatch(/^WARNING /);
    // What the file holds is the updater's, and none of it is written into the log.
    expect(warnings[0]).not.toContain('0.2.0');
  });

  it('answers a word the updater wrote that it does not know as it is, and leaves out a member it does not know', async () => {
    const machine = await startUpdatingMachine();
    writeFileSync(
      machine.statePath,
      JSON.stringify({
        ...stateFile({
          activity: 'REBOOTING',
          last_run: runFile({ channel: 'nightly', outcome: 'PARTLY_UPDATED', reason: 'DISK_FULL', finished_at: minutesAgo(1) }),
        }),
        added_by_a_later_updater: true,
      })
    );

    const update = await machine.read();

    expect(update).toMatchObject({
      activity: 'REBOOTING',
      last_run: { channel: 'nightly', outcome: 'PARTLY_UPDATED', reason: 'DISK_FULL' },
    });
    expect(Object.keys(update)).toEqual(['installed_version', 'activity', 'last_run']);
  });
});

describe('the start of a machine’s update, on its agent side', () => {
  const START = { channel: 'stable', version: '0.3.0' };

  it('writes the channel and the version where the unit reads them, starts the unit without waiting, and answers the run as under way', async () => {
    const machine = await startUpdatingMachine();
    const before = Date.now();

    const update = updateOf(await machine.start(START));

    expect(readFileSync(machine.runRequestPath, 'utf-8')).toBe(
      'DOORWAY_UPDATE_CHANNEL=stable\nDOORWAY_UPDATE_VERSION=0.3.0\n'
    );
    expect(modeOf(machine.runRequestPath)).toBe(0o600);
    expect(modeOf(dirname(machine.runRequestPath))).toBe(0o700);
    expect(machine.systemctl.readCalls()).toEqual([RUN_CALL]);
    expect(update).toEqual({
      installed_version: '0.0.0+vectors',
      activity: 'DOWNLOADING',
      last_run: {
        target_version: '0.3.0',
        from_version: '0.0.0+vectors',
        channel: 'stable',
        started_at: expect.stringMatching(/^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$/) as string,
        finished_at: null,
        outcome: null,
        reason: null,
        is_way_back_kept: false,
        log_tail: '',
      },
    });
    expect(Date.parse(update.last_run?.started_at ?? '')).toBeGreaterThan(before - 1000);
  });

  it('does not wait for the unit, which it starts with the option that has systemctl return at once', async () => {
    // The stand-in ends only when the test lets it, as a systemctl that waited for the run would.
    const gatePath = join(makeTemporaryDirectory(), 'the-run-may-end');
    const machine = await startUpdatingMachine({
      script: `case "$*" in *--no-block*) exit 0;; esac\n${shellWaitFor(gatePath)}`,
    });

    const answer = await machine.start(START);
    writeFileSync(gatePath, '');

    expect(answer.status).toBe(200);
    expect(machine.systemctl.readCalls()).toEqual([RUN_CALL]);
  });

  it('answers the same and starts nothing when it is sent a second time, and both reads answer the run too', async () => {
    const machine = await startUpdatingMachine();

    const first = await machine.start(START);
    const second = await machine.start(START);
    const read = await machine.read();

    expect(second).toEqual(first);
    expect(read).toEqual(updateOf(first));
    expect((await machine.operate('update')).body).toEqual(read);
    expect(machine.systemctl.readCalls()).toEqual([RUN_CALL]);
  });

  it('answers what the updater says of the run once its state names it', async () => {
    const machine = await startUpdatingMachine();
    const lastRunBefore = runFile({
      target_version: '0.2.0',
      started_at: '2026-11-20T09:00:00Z',
      finished_at: '2026-11-20T09:01:00Z',
      outcome: 'UPDATED',
    });
    machine.writeState(stateFile({ last_run: lastRunBefore }));

    const started = updateOf(await machine.start(START));
    // The updater marks the run before it writes its state, and the run it names until then is the last one.
    machine.markUnfinished();
    const marked = await machine.read();
    const failedRun = runFile({ finished_at: new Date().toISOString(), outcome: 'FAILED', reason: 'VERSION_NOT_FOUND' });
    machine.writeState(stateFile({ last_run: failedRun }));
    rmSync(machine.unfinishedPath);
    const ended = await machine.read();

    expect(started.last_run?.target_version).toBe('0.3.0');
    expect(marked).toEqual(started);
    expect(ended.activity).toBe('IDLE');
    expect(ended.last_run).toEqual({ ...failedRun, log_tail: '' });
  });

  it('answers what the updater says of a run that started within the second the run before it started in', async () => {
    const machine = await startUpdatingMachine();
    const startedAt = new Date().toISOString().replace(/\.[0-9]{3}Z$/, 'Z');
    // A run that fails at once, as one for a version the repository does not hold, leaves the next one the same second.
    machine.writeState(
      stateFile({
        last_run: runFile({ target_version: '0.9.0', started_at: startedAt, finished_at: startedAt, outcome: 'FAILED', reason: 'VERSION_NOT_FOUND' }),
      })
    );

    await machine.start(START);
    const failedRun = runFile({ started_at: startedAt, finished_at: startedAt, outcome: 'FAILED', reason: 'NOT_NEWER' });
    machine.writeState(stateFile({ last_run: failedRun }));

    expect((await machine.read()).last_run).toEqual({ ...failedRun, log_tail: '' });
  });

  it('shows a run whose unit it started for two minutes, and then answers the updater’s state, which never named it', async () => {
    const startedAt = new Date('2026-12-01T10:20:00Z');
    vi.useFakeTimers({ toFake: ['Date'], now: startedAt });
    const machine = await startUpdatingMachine();

    await machine.start(START);
    vi.setSystemTime(startedAt.getTime() + 2 * MINUTE_MILLISECONDS);
    const shown = await machine.read();
    vi.setSystemTime(startedAt.getTime() + 2 * MINUTE_MILLISECONDS + 1000);
    const forgotten = await machine.read();

    expect(shown).toMatchObject({ activity: 'DOWNLOADING', last_run: { started_at: '2026-12-01T10:20:00Z' } });
    expect(forgotten).toMatchObject({ activity: 'IDLE', last_run: null });
  });

  it('refuses a start for another version while the run it started is not yet in the updater’s state', async () => {
    const machine = await startUpdatingMachine();

    await machine.start(START);
    const another = await machine.start({ channel: 'stable', version: '0.4.0' });

    expect(another).toEqual({
      status: 409,
      body: { error: 'The machine is in the middle of an update to 0.3.0, which another does not replace.' },
    });
    expect(readFileSync(machine.runRequestPath, 'utf-8')).toContain('DOORWAY_UPDATE_VERSION=0.3.0\n');
    expect(machine.systemctl.readCalls()).toEqual([RUN_CALL]);
  });

  it('starts one run when two starts for two versions arrive together, and refuses the other', async () => {
    const machine = await startUpdatingMachine();

    const answers = await Promise.all([machine.start(START), machine.start({ channel: 'stable', version: '0.4.0' })]);

    expect(answers.map((answer) => answer.status).sort()).toEqual([200, 409]);
    expect(machine.systemctl.readCalls()).toEqual([RUN_CALL]);
  });

  it('answers the state and starts nothing for the version a run is under way for', async () => {
    const machine = await startUpdatingMachine();
    machine.writeState(stateFile({ activity: 'VERIFYING', last_run: runFile({ started_at: minutesAgo(2) }) }));
    machine.markUnfinished();

    const answer = await machine.start(START);

    expect(updateOf(answer)).toEqual(await machine.read());
    expect(updateOf(answer).activity).toBe('VERIFYING');
    expectNothingStarted(machine);
  });

  it('refuses a start for another version than the one a run is under way for, and writes and starts nothing', async () => {
    const machine = await startUpdatingMachine();
    machine.writeState(stateFile({ activity: 'DOWNLOADING', last_run: runFile({ started_at: minutesAgo(1) }) }));
    machine.markUnfinished();

    const answer = await machine.start({ channel: 'stable', version: '0.4.0' });

    expect(answer).toEqual({
      status: 409,
      body: { error: 'The machine is in the middle of an update to 0.3.0, which another does not replace.' },
    });
    expectNothingStarted(machine);
  });

  it('refuses a start while a run is unfinished that nothing names the version of, until that run has stalled', async () => {
    const machine = await startUpdatingMachine();
    machine.markUnfinished();

    const refused = await machine.start(START);
    const callsWhenRefused = machine.systemctl.readCalls();
    machine.markUnfinished(11);
    const taken = await machine.start(START);

    expect(refused).toEqual({
      status: 409,
      body: { error: 'The machine is in the middle of an update, which another does not replace.' },
    });
    expect(callsWhenRefused).toEqual([]);
    // Nothing says which version to wait for, so the start takes the stalled run's place.
    expect(updateOf(taken)).toMatchObject({ activity: 'DOWNLOADING', last_run: { target_version: '0.3.0' } });
    expect(machine.systemctl.readCalls()).toEqual([RUN_CALL]);
  });

  it('answers the state and starts nothing for the version the machine runs', async () => {
    const machine = await startUpdatingMachine();

    const answer = await machine.start({ channel: 'stable', version: '0.0.0+vectors' });

    expect(updateOf(answer)).toEqual({ installed_version: '0.0.0+vectors', activity: 'IDLE', last_run: null });
    expectNothingStarted(machine);
  });

  it('answers the state and starts nothing for the version the machine runs, whatever run is under way for another', async () => {
    const machine = await startUpdatingMachine();
    machine.writeState(stateFile({ activity: 'DOWNLOADING', last_run: runFile({ started_at: minutesAgo(1) }) }));
    machine.markUnfinished();

    const answer = await machine.start({ channel: 'stable', version: '0.0.0+vectors' });

    expect(updateOf(answer)).toMatchObject({ activity: 'DOWNLOADING', last_run: { target_version: '0.3.0' } });
    expectNothingStarted(machine);
  });

  it('starts the unit again for the version a stalled run was for, and no longer answers the run as stalled', async () => {
    const machine = await startUpdatingMachine();
    const stalledRun = runFile({ started_at: minutesAgo(30) });
    machine.writeState(stateFile({ activity: 'INSTALLING', last_run: stalledRun }));
    machine.markUnfinished(30);
    const before = await machine.read();

    const answer = await machine.start(START);
    const again = await machine.start(START);

    expect(before.activity).toBe('STALLED');
    expect(updateOf(answer)).toMatchObject({ activity: 'INSTALLING', last_run: { ...stalledRun, log_tail: '' } });
    expect(again).toEqual(answer);
    expect(readFileSync(machine.runRequestPath, 'utf-8')).toBe(
      'DOORWAY_UPDATE_CHANNEL=stable\nDOORWAY_UPDATE_VERSION=0.3.0\n'
    );
    expect(machine.systemctl.readCalls()).toEqual([RUN_CALL]);
  });

  it('takes a stalled run up with the channel it was started with, whichever one the start names', async () => {
    const machine = await startUpdatingMachine();
    const stalledRun = runFile({ channel: 'stable', started_at: minutesAgo(30) });
    machine.writeState(stateFile({ activity: 'ROLLING_BACK', last_run: stalledRun }));
    machine.markUnfinished(30);

    const answer = await machine.start({ channel: 'beta', version: '0.3.0' });

    // The updater carries on only the request the run was started with: any other is a new run to it.
    expect(readFileSync(machine.runRequestPath, 'utf-8')).toBe(
      'DOORWAY_UPDATE_CHANNEL=stable\nDOORWAY_UPDATE_VERSION=0.3.0\n'
    );
    expect(updateOf(answer)).toMatchObject({ activity: 'ROLLING_BACK', last_run: { ...stalledRun, log_tail: '' } });
    expect(machine.systemctl.readCalls()).toEqual([RUN_CALL]);
  });

  it('takes a stalled run up with the channel the start names when the run names none it knows', async () => {
    const machine = await startUpdatingMachine();
    machine.writeState(
      stateFile({ activity: 'INSTALLING', last_run: runFile({ channel: 'nightly', started_at: minutesAgo(30) }) })
    );
    machine.markUnfinished(30);

    await machine.start({ channel: 'beta', version: '0.3.0' });

    expect(readFileSync(machine.runRequestPath, 'utf-8')).toBe(
      'DOORWAY_UPDATE_CHANNEL=beta\nDOORWAY_UPDATE_VERSION=0.3.0\n'
    );
  });

  it('starts the unit again for a stalled run to the version the machine already runs, which the updater has still to end', async () => {
    const machine = await startUpdatingMachine();
    machine.writeState(
      stateFile({
        activity: 'VERIFYING',
        last_run: runFile({ target_version: '0.0.0+vectors', from_version: '0.0.0+older', started_at: minutesAgo(30) }),
      })
    );
    machine.markUnfinished(30);

    const answer = await machine.start({ channel: 'stable', version: '0.0.0+vectors' });

    expect(updateOf(answer).activity).toBe('VERIFYING');
    expect(machine.systemctl.readCalls()).toEqual([RUN_CALL]);
  });

  it('answers a run it took up again as stalled once more when it is still unfinished ten minutes later', async () => {
    const takenUpAt = new Date('2026-12-01T11:00:00Z');
    vi.useFakeTimers({ toFake: ['Date'], now: takenUpAt });
    const machine = await startUpdatingMachine();
    machine.writeState(
      stateFile({ activity: 'INSTALLING', last_run: runFile({ started_at: '2026-12-01T10:20:00Z' }) })
    );
    machine.markUnfinished(40);

    await machine.start(START);
    vi.setSystemTime(takenUpAt.getTime() + 10 * MINUTE_MILLISECONDS);
    const underWay = await machine.read();
    vi.setSystemTime(takenUpAt.getTime() + 10 * MINUTE_MILLISECONDS + 1000);
    const stalled = await machine.read();

    expect(underWay.activity).toBe('INSTALLING');
    expect(stalled.activity).toBe('STALLED');
  });

  it('refuses a start for another version than the one a stalled run was for, and takes that run up so that it ends', async () => {
    const machine = await startUpdatingMachine();
    machine.writeState(stateFile({ activity: 'INSTALLING', last_run: runFile({ started_at: minutesAgo(30) }) }));
    machine.markUnfinished(30);

    const answer = await machine.start({ channel: 'beta', version: '0.4.0' });
    const after = await machine.read();
    const again = await machine.start({ channel: 'beta', version: '0.4.0' });

    expect(answer).toEqual({
      status: 409,
      body: { error: 'The machine is in the middle of an update to 0.3.0, which another does not replace.' },
    });
    // The unit is handed the stalled run's own request, which the updater carries on, and not the one refused.
    expect(readFileSync(machine.runRequestPath, 'utf-8')).toBe(
      'DOORWAY_UPDATE_CHANNEL=stable\nDOORWAY_UPDATE_VERSION=0.3.0\n'
    );
    expect(after.activity).toBe('INSTALLING');
    // The run that was taken up is under way again, so a second start is refused and starts nothing more.
    expect(again.status).toBe(409);
    expect(machine.systemctl.readCalls()).toEqual([RUN_CALL]);
  });

  it.each([
    ['no channel it knows', { channel: 'nightly' }],
    ['a version that holds a second line', { target_version: '0.3.0\nDOORWAY_UPDATE_CHANNEL=alpha' }],
    ['a version that begins with a letter', { target_version: 'v0.3.0' }],
  ])(
    'starts the run a start for another version asks for in the place of a stalled run of %s',
    async (_name, stalledRun) => {
      const machine = await startUpdatingMachine();
      machine.writeState(
        stateFile({ activity: 'INSTALLING', last_run: runFile({ ...stalledRun, started_at: minutesAgo(30) }) })
      );
      machine.markUnfinished(30);

      const answer = await machine.start({ channel: 'beta', version: '0.4.0' });

      // The updater reads such a state as no run, so there is none to carry on or to wait for.
      expect(updateOf(answer)).toMatchObject({ activity: 'DOWNLOADING', last_run: { target_version: '0.4.0' } });
      expect(readFileSync(machine.runRequestPath, 'utf-8')).toBe(
        'DOORWAY_UPDATE_CHANNEL=beta\nDOORWAY_UPDATE_VERSION=0.4.0\n'
      );
      expect(machine.systemctl.readCalls()).toEqual([RUN_CALL]);
    }
  );

  it('refuses a start for another version than a run of no channel it knows was for until that run has stalled', async () => {
    const machine = await startUpdatingMachine();
    machine.writeState(
      stateFile({ activity: 'INSTALLING', last_run: runFile({ channel: 'nightly', started_at: minutesAgo(1) }) })
    );
    machine.markUnfinished(1);

    const answer = await machine.start({ channel: 'beta', version: '0.4.0' });

    expect(answer.status).toBe(409);
    expectNothingStarted(machine);
  });

  it.each(['stable', 'beta', 'alpha'])('takes the channel %s', async (channel) => {
    const machine = await startUpdatingMachine();

    const answer = await machine.start({ channel, version: '0.3.0' });

    expect(updateOf(answer).last_run?.channel).toBe(channel);
    expect(readFileSync(machine.runRequestPath, 'utf-8')).toBe(
      `DOORWAY_UPDATE_CHANNEL=${channel}\nDOORWAY_UPDATE_VERSION=0.3.0\n`
    );
  });

  it.each([
    ['0.3.0', 'a release'],
    ['0.3.0~dev.20261201T101500.4f2a9c1b77de', 'a development build'],
    ['1:2.0-1+b2', 'no version: it holds a colon'],
    ['v0.3.0', 'no version: it begins with a letter'],
    ['', 'no version: it is empty'],
    ['0.3.0 ', 'no version: it ends with a space'],
    ['0.3.0\n', 'no version: it ends with a line break'],
    ['0.3.0\nDOORWAY_UPDATE_CHANNEL=alpha', 'no version: it holds a second line'],
    ['0.3.0;reboot', 'no version: it holds a semicolon'],
    ['0.3.0$(reboot)', 'no version: it holds a dollar sign'],
    ['0/../../etc', 'no version: it holds a slash'],
    [`0${'.1'.repeat(31)}a`, 'a version of 64 characters'],
    [`0${'.1'.repeat(32)}`, 'no version: it is 65 characters long'],
  ])('takes %j as %s', async (version, kind) => {
    const machine = await startUpdatingMachine();

    const answer = await machine.start({ channel: 'stable', version });

    if (kind.startsWith('no version')) {
      expect(answer).toEqual({
        status: 400,
        body: { error: expect.stringMatching(/^Invalid request body: 'version' /) as string },
      });
      expectNothingStarted(machine);
    } else {
      expect(answer.status).toBe(200);
      expect(readFileSync(machine.runRequestPath, 'utf-8')).toBe(
        `DOORWAY_UPDATE_CHANNEL=stable\nDOORWAY_UPDATE_VERSION=${version}\n`
      );
      expect(machine.systemctl.readCalls()).toEqual([RUN_CALL]);
    }
  });

  it.each([
    ['a channel that is none of the three', { channel: 'nightly', version: '0.3.0' }, "'channel'"],
    ['a channel with something after it', { channel: 'stable\nDOORWAY_UPDATE_VERSION=0.1.0', version: '0.3.0' }, "'channel'"],
    ['a channel in other letters', { channel: 'Stable', version: '0.3.0' }, "'channel'"],
    ['a channel that is no text', { channel: 3, version: '0.3.0' }, "'channel'"],
    ['no channel', { version: '0.3.0' }, "'channel'"],
    ['no version', { channel: 'stable' }, "'version'"],
    ['a version that is no text', { channel: 'stable', version: 3 }, "'version'"],
    ['a member it does not take', { channel: 'stable', version: '0.3.0', unit: 'reboot.target' }, "unknown field(s): 'unit'"],
    ['a body that is no object', ['stable', '0.3.0'], 'expected a JSON object'],
    ['a body that is no JSON', '{"channel": "stable", ', 'not valid JSON'],
    ['no body', undefined, 'empty body'],
  ])('is refused for %s, and nothing is written or started', async (_name, body, said) => {
    const machine = await startUpdatingMachine();

    const answer = await machine.start(body);

    expect(answer).toEqual({ status: 400, body: { error: expect.stringContaining(said) as string } });
    expect((answer.body as { error: string }).error).toMatch(/^Invalid request body: /);
    expectNothingStarted(machine);
  });

  it('fails as the doorway’s own failure when systemd does not take the unit’s start, and shows no run', async () => {
    const machine = await startUpdatingMachine({ script: "echo 'Unit not found.' >&2\nexit 5" });

    const answer = await machine.start(START);

    expect(answer).toEqual({
      status: 500,
      body: { error: 'Internal error: the doorway failed to answer the request.' },
    });
    expect(machine.logger.lines).toContainEqual(expect.stringContaining('could not be started (5): Unit not found.'));
    expect(await machine.read()).toMatchObject({ activity: 'IDLE', last_run: null });
  });

  it('fails as the doorway’s own failure on a machine with no systemctl where the doorway looks for it', async () => {
    const machine = await startUpdatingMachine({ isSystemctlInstalled: false });

    const answer = await machine.start(START);

    expect(answer.status).toBe(500);
    expect(machine.logger.lines).toContainEqual(expect.stringContaining('could not be run'));
  });
});

describe('who may ask a machine for its update', () => {
  const START = { channel: 'stable', version: '0.3.0' };

  it.each([
    ['no password', {}],
    ['another password', { [GATEWAY_PASSWORD_HEADER_NAME]: 'not-the-password-of-this-machine' }],
  ])('refuses a read and a start that present %s, as any request of an agent, and starts nothing', async (_name, headers) => {
    const machine = await startUpdatingMachine();
    const send = async (method: string, path: string, body?: string): Promise<AgentAnswer> =>
      agentAnswerOf(await requestOverTcp('127.0.0.1', machine.agentPort, { method, path, headers, body }));

    const read = await send('GET', UPDATE_PATH);
    const start = await send('POST', UPDATE_PATH, JSON.stringify(START));
    const ofAnotherRoute = await send('GET', '/permissions/self');

    expect(read).toEqual({
      status: 401,
      body: { error: 'Unauthorized: invalid or missing Latchkey gateway password.', latchkeyError: true },
    });
    expect(start).toEqual(read);
    expect(ofAnotherRoute).toEqual(read);
    expectNothingStarted(machine);
  });

  it('lets every agent of the machine ask, by a permission the machine’s own policy starts with', async () => {
    const machine = await startUpdatingMachine();

    const policy = JSON.parse(readFileSync(join(machine.layout.latchkeyDirectory, 'permissions.json'), 'utf-8')) as {
      rules: Record<string, string[]>[];
      schemas: JsonObject;
    };

    expect(policy.rules.find((rule) => 'latchkey-self' in rule)?.['latchkey-self']).toContain(MACHINE_UPDATE_PERMISSION);
    expect(policy.schemas[MACHINE_UPDATE_PERMISSION]).toEqual({
      properties: { path: { const: UPDATE_PATH } },
      required: ['path'],
    });
    expect((await machine.asAgent('GET', UPDATE_PATH)).status).toBe(200);
    expect((await machine.start(START)).status).toBe(200);
  });

  it('gives a policy from before the route the permission for it when the doorway starts', async () => {
    const machine = await startUpdatingMachine({
      prepare: (layout) => {
        writeMachineFile(layout, 'permissions.json', JSON.stringify(seedPolicyWithoutUpdatePermission()));
        writeMachineFile(layout, 'permissions-format-version', '2\n');
      },
    });

    expect((await machine.asAgent('GET', UPDATE_PATH)).status).toBe(200);
  });

  it('answers an agent whose policy does not name the route as the gateway answers any request a policy does not allow', async () => {
    const machine = await startUpdatingMachine({
      prepare: (layout) => {
        // A policy a newer build wrote is one this doorway leaves as it finds it.
        writeMachineFile(layout, 'permissions.json', JSON.stringify(seedPolicyWithoutUpdatePermission()));
        writeMachineFile(layout, 'permissions-format-version', '3\n');
      },
    });

    const read = await machine.asAgent('GET', UPDATE_PATH);
    const start = await machine.start(START);

    expect(read).toEqual({ status: 403, body: { error: expect.any(String) as string, latchkeyError: true } });
    expect(start).toEqual(read);
    expectNothingStarted(machine);
  });

  it.each([
    ['DELETE', UPDATE_PATH, 404],
    ['PUT', UPDATE_PATH, 404],
    ['GET', `${UPDATE_PATH}/`, 403],
    ['POST', `${UPDATE_PATH}/start`, 403],
    ['GET', '/machine', 403],
  ])('serves nothing at %s %s', async (method, path, status) => {
    const machine = await startUpdatingMachine();

    const answer = await machine.asAgent(method, path, method === 'POST' || method === 'PUT' ? START : undefined);

    expect(answer.status).toBe(status);
    if (status === 404) {
      expect(answer.body).toEqual({ error: `This machine serves nothing at ${method} ${path}.` });
    }
    expectNothingStarted(machine);
  });
});

describe('the unit of the updater, as the doorway starts it', () => {
  it('runs systemctl with the arguments of the unit and nothing of its own environment', async () => {
    const root = makeTemporaryDirectory();
    const systemctlPath = join(root, 'systemctl');
    const environmentPath = join(root, 'environment');
    const systemctl = writeStandInSystemctl(systemctlPath, `env > '${environmentPath}'`);

    await createSystemctlUpdaterUnit(systemctlPath).start();

    expect(systemctl.readCalls()).toEqual([RUN_CALL]);
    const handed = readFileSync(environmentPath, 'utf-8')
      .split('\n')
      .filter((line) => line !== '' && !/^(PWD|SHLVL|OLDPWD|_)=/.test(line));
    expect(handed).toEqual(['PATH=/usr/sbin:/usr/bin:/sbin:/bin']);
  });

  it('fails when there is no systemctl at the path, and when the start is not taken', async () => {
    const root = makeTemporaryDirectory();
    writeStandInSystemctl(join(root, 'systemctl'), 'exit 1');

    await expect(createSystemctlUpdaterUnit(join(root, 'no-systemctl')).start()).rejects.toThrow(UpdaterUnitError);
    await expect(createSystemctlUpdaterUnit(join(root, 'systemctl')).start()).rejects.toThrow(UpdaterUnitError);
  });
});

describe('the health line of a machine’s doorway', () => {
  function readHealthLine(layout: MachineLayout): string {
    return readFileSync(layout.configuration.healthFilePath, 'utf-8');
  }

  it('is written when the owner side is up, whole and for root alone, on a machine whose agent listener never changes', async () => {
    const layout = makeMachineLayout();
    // A machine that lost its key serves no agent from its first look at its files on, so nothing changes.
    writeMachineFile(layout, 'credentials.json.enc', 'a store whose key was lost');

    await startMachine(layout);

    expect(readHealthLine(layout)).toBe('0.0.0+vectors NOT_SERVING KEY_MISSING\n');
    expect(modeOf(layout.configuration.healthFilePath)).toBe(0o600);
  });

  it('says why no agent is served, then that agents are served once they are, then why they no longer are', async () => {
    const layout = makeMachineLayout();
    const doorway = await startMachine(layout);
    const beforeProvisioning = readHealthLine(layout);

    await provisionMachine(layout, doorway);
    const serving = readHealthLine(layout);
    rmSync(join(layout.latchkeyDirectory, 'gateway.conf'));
    await sendDocument(layout, 'apply-state', { restart_gateway: '1' });
    const afterwards = readHealthLine(layout);

    expect(beforeProvisioning).toBe('0.0.0+vectors NOT_SERVING PASSWORD_MISSING\n');
    expect(serving).toBe('0.0.0+vectors SERVING -\n');
    expect(afterwards).toBe('0.0.0+vectors NOT_SERVING LISTEN_ADDRESS_MISSING\n');
  });

  it('names the version of the package the doorway was started from', async () => {
    const made = makeMachineLayout();
    const layout = { ...made, configuration: { ...made.configuration, packageVersion: '0.3.0~dev.20261201T101500.4f2a' } };

    await startMachine(layout);

    expect(readHealthLine(layout)).toBe('0.3.0~dev.20261201T101500.4f2a NOT_SERVING PASSWORD_MISSING\n');
  });

  it('is gone once the doorway has stopped', async () => {
    const layout = makeMachineLayout();
    const doorway = await startMachine(layout);
    await provisionMachine(layout, doorway);

    await doorway.stop();

    expect(existsSync(layout.configuration.healthFilePath)).toBe(false);
  });

  it('does not keep the doorway from starting where it cannot be written, which the log says', async () => {
    const made = makeMachineLayout();
    const blockingFilePath = join(made.root, 'a-file-and-no-directory');
    writeFileSync(blockingFilePath, '');
    const layout = {
      ...made,
      configuration: { ...made.configuration, healthFilePath: join(blockingFilePath, 'health') },
    };
    const logger = createRecordingLogger();

    await startMachine(layout, logger);

    const status = (await sendOperation(layout.configuration.ownerSocketPath, 'status')).body as DoorwayStatus;
    expect(status.role).toBe('machine');
    expect(logger.lines).toContainEqual(expect.stringMatching(/^ERROR The health line could not be written/));
  });
});
