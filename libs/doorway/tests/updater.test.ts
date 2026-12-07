import { execFileSync, spawn } from 'node:child_process';
import { chmodSync, cpSync, existsSync, mkdirSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { afterEach, describe, expect, it } from 'vitest';

import { UPDATE_VERSION_PATTERN } from '../src/operations/types.js';
import { RUN_STALL_MILLISECONDS } from '../src/operations/update.js';
import {
  PACKAGES_NO_PLAN_MAY_REMOVE,
  PLAN_THAT_INSTALLS,
  POSIX_SHELL,
  UPDATER_PATH,
  USUAL_DEPENDENCIES,
  isProgramAvailable,
  readUsualPackage,
  textOf,
} from './packageSupport.js';
import { makeTemporaryDirectory, readRecordedCalls, type UpdaterStateFile } from './support.js';

const STAND_INS_DIRECTORY = join(dirname(fileURLToPath(import.meta.url)), 'fixtures', 'updater_stand_ins');
// The updater takes its lock with flock and bounds each read and download with timeout, and the stand-in for
// dpkg has the real one order versions.
const CAN_RUN_UPDATER = isProgramAvailable('flock') && isProgramAvailable('dpkg') && isProgramAvailable('timeout');
const REAL_DATE = execFileSync('sh', ['-c', 'command -v date']).toString('utf-8').trim();
const TIME_PATTERN = /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$/;
const POLL_MILLISECONDS = 20;
const WAIT_MILLISECONDS = 15_000;

interface MachineOptions {
  /** The version of the doorway dpkg holds as installed. */
  readonly installed?: string;
  /** The versions the channel's index lists. */
  readonly index?: readonly string[];
  /** The versions whose package the repository holds. */
  readonly pool?: readonly string[];
  /** The health line of the doorway that is running, or null for a doorway that is not. */
  readonly health?: string | null;
  /** The health line the doorway of each version writes once its package is installed. A version left out writes none. */
  readonly healthAfter?: Readonly<Record<string, string>>;
}

interface Machine {
  readonly root: string;
  readonly stateDirectory: string;
  readonly requestDirectory: string;
  readonly healthFile: string;
  readonly sourcesFile: string;
  /** Where apt keeps the doorway's index, apart from the machine's own lists. The updater makes it. */
  readonly listsDirectory: string;
  /** Where apt keeps the packages it downloads. */
  readonly archivesDirectory: string;
  readonly scenarioDirectory: string;
  readonly updaterPath: string;
}

const SOURCES_ENTRY =
  'Types: deb\n' +
  'URIs: https://apt.imbuepackages.com/doorway/release\n' +
  'Suites: stable\n' +
  'Components: main\n' +
  'Signed-By: /usr/share/keyrings/imbue-doorway-archive-keyring.asc\n';

const USUAL_VERSIONS = ['0.1.0', '0.2.0', '0.3.0'] as const;

/**
 * A scratch machine: the updater the package carries, stand-ins for apt and
 * dpkg ahead of the real ones on its PATH, and the files it reads and writes.
 * It runs 0.2.0, serving agents, and follows a channel that lists 0.3.0.
 */
function makeMachine(options: MachineOptions = {}): Machine {
  const root = makeTemporaryDirectory();
  const machine: Machine = {
    root,
    stateDirectory: join(root, 'state'),
    requestDirectory: join(root, 'run-update'),
    healthFile: join(root, 'run-doorway', 'health'),
    sourcesFile: join(root, 'sources', 'imbue-doorway.sources'),
    listsDirectory: join(root, 'apt-lists'),
    archivesDirectory: join(root, 'archives'),
    scenarioDirectory: join(root, 'scenario'),
    updaterPath: join(root, 'update'),
  };
  cpSync(STAND_INS_DIRECTORY, join(root, 'bin'), { recursive: true });
  for (const name of readdirSync(join(root, 'bin'))) {
    chmodSync(join(root, 'bin', name), 0o755);
  }
  writeFileSync(machine.updaterPath, textOf(readUsualPackage().dataFiles, UPDATER_PATH));
  mkdirSync(dirname(machine.healthFile), { recursive: true });
  mkdirSync(dirname(machine.sourcesFile), { recursive: true });
  writeFileSync(machine.sourcesFile, SOURCES_ENTRY);
  mkdirSync(join(machine.scenarioDirectory, 'pool'), { recursive: true });
  mkdirSync(join(machine.scenarioDirectory, 'health-after'));
  writeFileSync(join(root, 'installed'), `ii \n${options.installed ?? '0.2.0'}\n`);
  writeFileSync(join(machine.scenarioDirectory, 'index'), (options.index ?? USUAL_VERSIONS).map((v) => `${v}\n`).join(''));
  for (const version of options.pool ?? USUAL_VERSIONS) {
    writeFileSync(join(machine.scenarioDirectory, 'pool', version), '');
  }
  const health = options.health === undefined ? '0.2.0 SERVING -' : options.health;
  if (health !== null) {
    writeFileSync(machine.healthFile, `${health}\n`);
  }
  const healthAfter = options.healthAfter ?? { '0.2.0': '0.2.0 SERVING -', '0.3.0': '0.3.0 SERVING -' };
  for (const [version, line] of Object.entries(healthAfter)) {
    writeFileSync(join(machine.scenarioDirectory, 'health-after', version), `${line}\n`);
  }
  return machine;
}

/** Have a step of the scenario happen: fail saying something, end the updater, or wait. */
function tell(machine: Machine, name: string, content = ''): void {
  writeFileSync(join(machine.scenarioDirectory, name), content);
}

function untell(machine: Machine, name: string): void {
  rmSync(join(machine.scenarioDirectory, name), { force: true });
}

/**
 * Have the updater's clock stand at the second given, so that the time a run has left at a step does not
 * depend on how fast it got there. A clock that stands never reaches the end of a wait, so only for a run
 * that ends without one. Moved only while the run is held at a step, when nothing reads it.
 */
function stopClockAt(machine: Machine, second: number): void {
  tell(machine, 'clock-seconds', `${String(second)}\n`);
}

interface Request {
  readonly channel?: string;
  readonly version?: string;
}

interface UpdaterExit {
  /** The exit status, or null for an updater that a signal ended. */
  readonly status: number | null;
  readonly signal: NodeJS.Signals | null;
  readonly stdout: string;
  readonly stderr: string;
}

interface StartedUpdater {
  /** The process group the updater and everything it runs are in. */
  readonly processGroup: number;
  readonly exited: Promise<UpdaterExit>;
}

const runningUpdaters = new Set<StartedUpdater>();

// A test that fails between a start and its exit leaves an updater running. It is ended here, before the hook of
// support.ts removes the directories it runs over: hooks run last defined first, and that one was defined on import.
afterEach(async () => {
  const leftRunning = [...runningUpdaters];
  for (const { processGroup } of leftRunning) {
    try {
      process.kill(-processGroup, 'SIGKILL');
    } catch (error) {
      // An updater that has exited, whose exit is yet to be read.
      if ((error as NodeJS.ErrnoException).code !== 'ESRCH') {
        throw error;
      }
    }
  }
  await Promise.allSettled(leftRunning.map((updater) => updater.exited));
});

/**
 * Start the updater as one of its units does: the subcommand as its one
 * argument, and what it is to install in its environment. It is started in a
 * process group of its own, which a scenario that cuts a run short ends whole.
 */
function startUpdater(
  machine: Machine,
  subcommand: string,
  request: Request = {},
  environment: Readonly<Record<string, string>> = {}
): StartedUpdater {
  // Each start finds the updater of the package that is installed, whatever an install put in its place.
  writeFileSync(machine.updaterPath, textOf(readUsualPackage().dataFiles, UPDATER_PATH));
  const child = spawn(
    POSIX_SHELL,
    [
      '-c',
      'printf \'%s\\n\' "$$" > "$DW_TEST_ROOT/updater-process-group"; exec "$0" "$@"',
      POSIX_SHELL,
      machine.updaterPath,
      subcommand,
    ],
    {
      detached: true,
      stdio: ['ignore', 'pipe', 'pipe'],
      env: {
        PATH: `${join(machine.root, 'bin')}:${process.env['PATH'] ?? ''}`,
        DW_TEST_ROOT: machine.root,
        DW_TEST_REAL_DPKG: execFileSync('sh', ['-c', 'command -v dpkg']).toString('utf-8').trim(),
        DW_TEST_REAL_DATE: REAL_DATE,
        DW_UPDATE_STATE_DIR: machine.stateDirectory,
        DW_UPDATE_REQUEST_DIR: machine.requestDirectory,
        DW_UPDATE_HEALTH_FILE: machine.healthFile,
        DW_UPDATE_SOURCES_FILE: machine.sourcesFile,
        DW_UPDATE_APT_LISTS_DIR: machine.listsDirectory,
        DW_UPDATE_APT_ARCHIVES_DIR: machine.archivesDirectory,
        DW_UPDATE_SH: POSIX_SHELL,
        DW_UPDATE_VERIFY_SECONDS: '1',
        DW_UPDATE_POLL_SECONDS: '0.05',
        DW_UPDATE_DPKG_LOCK_SECONDS: '5',
        DW_UPDATE_ROLLBACK_LOCK_SECONDS: '5',
        ...(request.channel === undefined ? {} : { DOORWAY_UPDATE_CHANNEL: request.channel }),
        ...(request.version === undefined ? {} : { DOORWAY_UPDATE_VERSION: request.version }),
        ...environment,
      },
    }
  );
  if (child.pid === undefined) {
    throw new Error('The updater could not be started.');
  }
  let stdout = '';
  let stderr = '';
  child.stdout.on('data', (chunk: Buffer) => {
    stdout += chunk.toString('utf-8');
  });
  child.stderr.on('data', (chunk: Buffer) => {
    stderr += chunk.toString('utf-8');
  });
  const started: StartedUpdater = {
    processGroup: child.pid,
    exited: new Promise<UpdaterExit>((resolve, reject) => {
      child.on('error', reject);
      child.on('close', (status, signal) => {
        runningUpdaters.delete(started);
        resolve({ status, signal, stdout, stderr });
      });
    }),
  };
  runningUpdaters.add(started);
  return started;
}

function runUpdater(
  machine: Machine,
  subcommand: string,
  request: Request = {},
  environment: Readonly<Record<string, string>> = {}
): Promise<UpdaterExit> {
  return startUpdater(machine, subcommand, request, environment).exited;
}

const UPDATE_TO_NEXT: Request = { channel: 'stable', version: '0.3.0' };

/** What has apt read the doorway's entry alone, into the doorway's own lists, with no cache of it kept. */
function scopeOf(machine: Machine): string {
  return (
    `-o Dir::Etc::sourcelist=${machine.sourcesFile} -o Dir::Etc::sourceparts=- ` +
    `-o Dir::State::lists=${machine.listsDirectory} -o Dir::Cache::pkgcache= -o Dir::Cache::srcpkgcache=`
  );
}

/** The InRelease files of the doorway's own lists on the machine, by name. */
function readIndexFiles(machine: Machine): readonly string[] {
  return existsSync(machine.listsDirectory)
    ? readdirSync(machine.listsDirectory).filter((name) => name.endsWith('_InRelease'))
    : [];
}

/** Wait until something is so, looking again every few milliseconds. */
async function waitUntil(isSo: () => boolean, what: string): Promise<void> {
  const deadline = Date.now() + WAIT_MILLISECONDS;
  while (!isSo()) {
    if (Date.now() > deadline) {
      throw new Error(`Waited ${String(WAIT_MILLISECONDS)} ms for ${what}.`);
    }
    await new Promise((resolve) => setTimeout(resolve, POLL_MILLISECONDS));
  }
}

function statePathOf(machine: Machine): string {
  return join(machine.stateDirectory, 'state.json');
}

function readState(machine: Machine): UpdaterStateFile {
  return JSON.parse(readFileSync(statePathOf(machine), 'utf-8')) as UpdaterStateFile;
}

function readInstalled(machine: Machine): string {
  return readFileSync(join(machine.root, 'installed'), 'utf-8');
}

function readCalls(machine: Machine): readonly string[] {
  return readRecordedCalls(join(machine.root, 'calls'));
}

/** What each recorded call was for, in order. */
function stepsOf(calls: readonly string[]): readonly string[] {
  return calls.map((call) => {
    if (call.startsWith('dpkg --configure -a')) {
      return 'configure';
    }
    if (/^apt-cache .* madison /.test(call)) {
      return 'list';
    }
    if (/^apt-cache .* show /.test(call)) {
      return 'dependencies';
    }
    if (/^apt-get .* update /.test(call)) {
      // A read that is given no lists directory of its own is one of the machine's own sources.
      return call.includes('Dir::State::lists=') ? 'read' : 'refresh';
    }
    if (/^apt-get .* satisfy -s /.test(call)) {
      return 'plan dependencies';
    }
    if (/^apt-get .* satisfy -y --download-only /.test(call)) {
      return 'fetch dependencies';
    }
    if (/^apt-get .* satisfy -y /.test(call)) {
      return 'install dependencies';
    }
    if (/^apt-get .* install -y --download-only imbue-doorway=/.test(call)) {
      return `fetch ${call.slice(call.lastIndexOf('=') + 1)}`;
    }
    if (/^apt-get .* download imbue-doorway=/.test(call)) {
      return `keep ${call.slice(call.lastIndexOf('=') + 1)}`;
    }
    if (/^apt-get .* install -y --allow-downgrades --reinstall \//.test(call)) {
      return 'put back';
    }
    if (/^apt-get .* install -y imbue-doorway=/.test(call)) {
      return `install ${call.slice(call.lastIndexOf('=') + 1)}`;
    }
    return call;
  });
}

/** What a run does up to keeping its way back, before anything on the machine is changed. */
const STEPS_TO_THE_WAY_BACK = ['configure', 'read', 'list', 'keep 0.2.0'] as const;
/** What a run does up to apt's plan for what the doorway depends on, which changes nothing either. */
const STEPS_TO_THE_PLAN = [...STEPS_TO_THE_WAY_BACK, 'dependencies', 'refresh', 'plan dependencies'] as const;
/** What a run does on a machine that holds everything the doorway depends on. */
const UPDATED_STEPS = [...STEPS_TO_THE_PLAN, 'fetch 0.3.0', 'install 0.3.0'] as const;

function isRunUnfinished(machine: Machine): boolean {
  return existsSync(join(machine.stateDirectory, 'unfinished'));
}

function readPreviousPackage(machine: Machine): string | null {
  const path = join(machine.stateDirectory, 'previous.deb');
  return existsSync(path) ? readFileSync(path, 'utf-8') : null;
}

function readHealth(machine: Machine): string | null {
  return existsSync(machine.healthFile) ? readFileSync(machine.healthFile, 'utf-8') : null;
}

/** Everything a run leaves on a machine but the times it happened at. */
function leftBy(machine: Machine): unknown {
  const state = readState(machine);
  expect(state.last_run?.started_at).toMatch(TIME_PATTERN);
  expect(state.last_run?.finished_at).toMatch(TIME_PATTERN);
  return {
    state: { ...state, last_run: { ...state.last_run, started_at: 'a time', finished_at: 'a time' } },
    installed: readInstalled(machine),
    previousPackage: readPreviousPackage(machine),
    health: readHealth(machine),
    isRunUnfinished: isRunUnfinished(machine),
    leftovers: readdirSync(machine.stateDirectory).sort(),
  };
}

const leftByUncutRuns = new Map<string, unknown>();

/**
 * What a run to the next version that nothing cuts short leaves, on a machine
 * made with the options given. Worked out once for each: nothing of it names
 * the machine it was read from.
 */
async function leftByAnUncutRun(options: MachineOptions = {}): Promise<unknown> {
  const key = JSON.stringify(options);
  if (!leftByUncutRuns.has(key)) {
    const uncut = makeMachine(options);
    await runUpdater(uncut, 'run', UPDATE_TO_NEXT);
    leftByUncutRuns.set(key, leftBy(uncut));
  }
  return leftByUncutRuns.get(key);
}

/** The request a run left unfinished, as the unit that takes it up at a boot reads it. */
function readUnfinishedRequest(machine: Machine): Request {
  const lines = readFileSync(join(machine.stateDirectory, 'unfinished'), 'utf-8').split('\n');
  expect(lines).toEqual([
    expect.stringMatching(/^DOORWAY_UPDATE_CHANNEL=[a-z]+$/),
    expect.stringMatching(/^DOORWAY_UPDATE_VERSION=/),
    '',
  ]);
  const version = lines[1]!.slice('DOORWAY_UPDATE_VERSION='.length);
  expect(version).toMatch(UPDATE_VERSION_PATTERN);
  return { channel: lines[0]!.slice('DOORWAY_UPDATE_CHANNEL='.length), version };
}

/** Put back the mark of the run to the next version, as an updater that was ended after it recorded the run's outcome leaves it. */
function leaveMarkOfEndedRun(machine: Machine): void {
  writeFileSync(
    join(machine.stateDirectory, 'unfinished'),
    'DOORWAY_UPDATE_CHANNEL=stable\nDOORWAY_UPDATE_VERSION=0.3.0\n'
  );
}

/** Run the update with a step of the scenario ending the updater, as a machine that loses power does. */
async function runCutShortAt(machine: Machine, step: string, request: Request = UPDATE_TO_NEXT): Promise<void> {
  tell(machine, `die-at-${step}`);
  const cut = await runUpdater(machine, 'run', request);
  expect(cut.signal).toBe('SIGKILL');
  expect(isRunUnfinished(machine)).toBe(true);
}

describe("the time the updater gives a run's waits", () => {
  const updater = textOf(readUsualPackage().dataFiles, UPDATER_PATH);

  function secondsOf(name: string): number {
    const found = new RegExp(`^: "\\$\\{${name}:=([0-9]+)\\}"$`, 'm').exec(updater);
    if (found === null) {
      throw new Error(`The updater sets no ${name}.`);
    }
    return Number(found[1]);
  }

  // The workspace's update waits as long for a run as the doorway takes to call one stalled.
  it('comes to less than the doorway takes to call a run stalled, for a run that goes back too', () => {
    const untilTheInstall = secondsOf('DW_UPDATE_INSTALL_BY_SECONDS');
    const forADoorwayToComeUp = secondsOf('DW_UPDATE_VERIFY_SECONDS');
    const toPutThePreviousPackageBack = secondsOf('DW_UPDATE_ROLLBACK_LOCK_SECONDS');

    expect(untilTheInstall + forADoorwayToComeUp + toPutThePreviousPackageBack + forADoorwayToComeUp).toBeLessThan(
      RUN_STALL_MILLISECONDS / 1000
    );
  });

  it("leaves a run that was ready in time the whole wait for dpkg's lock to install the doorway", () => {
    expect(secondsOf('DW_UPDATE_PREPARE_SECONDS') + secondsOf('DW_UPDATE_DPKG_LOCK_SECONDS')).toBeLessThanOrEqual(
      secondsOf('DW_UPDATE_INSTALL_BY_SECONDS')
    );
    expect(secondsOf('DW_UPDATE_ROLLBACK_LOCK_SECONDS')).toBeLessThanOrEqual(secondsOf('DW_UPDATE_DPKG_LOCK_SECONDS'));
  });
});

describe.skipIf(!CAN_RUN_UPDATER)('the updater of a machine', () => {
  describe('running an update', () => {
    it('installs the version asked for, and ends as updated once its doorway says it is up', async () => {
      const machine = makeMachine();

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit).toMatchObject({ status: 0, stderr: '' });
      expect(exit.stdout).toContain('the update to 0.3.0 ended as UPDATED');
      expect(stepsOf(readCalls(machine))).toEqual(UPDATED_STEPS);
      expect(readInstalled(machine)).toBe('ii \n0.3.0\n');
      const state = readState(machine);
      expect(state).toEqual({
        installed_version: '0.3.0',
        activity: 'IDLE',
        last_run: {
          target_version: '0.3.0',
          from_version: '0.2.0',
          channel: 'stable',
          started_at: expect.stringMatching(TIME_PATTERN),
          finished_at: expect.stringMatching(TIME_PATTERN),
          outcome: 'UPDATED',
          reason: null,
          is_way_back_kept: true,
        },
      });
      // The members the doorway reads, each always there (src/operations/update.ts).
      expect(Object.keys(state)).toEqual(['installed_version', 'activity', 'last_run']);
      // The package that was installed before, which the run kept as its way back.
      expect(readPreviousPackage(machine)).toBe('package 0.2.0\n');
      expect(isRunUnfinished(machine)).toBe(false);
      expect(readdirSync(machine.stateDirectory).sort()).toEqual([
        'last.log',
        'lock',
        'previous.deb',
        'state.json',
      ]);
      expect(readFileSync(join(machine.stateDirectory, 'last.log'), 'utf-8')).toContain(
        'updating from 0.2.0 to 0.3.0 on stable'
      );
    });

    it("reads no repository of the machine but the doorway's own, into a lists directory of the doorway's own", async () => {
      const machine = makeMachine();

      await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(readCalls(machine).slice(1, 3)).toEqual([
        `apt-get -o DPkg::Lock::Timeout=5 -o Dpkg::Use-Pty=0 ${scopeOf(machine)} update ` +
          '-o APT::Update::Error-Mode=any -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20',
        `apt-cache ${scopeOf(machine)} madison imbue-doorway`,
      ]);
    });

    it("makes the lists directory for all to read, leaves apt to make the child it downloads into, and finds the index's InRelease there", async () => {
      const machine = makeMachine();

      await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(statSync(machine.listsDirectory).mode & 0o777).toBe(0o755);
      expect(existsSync(join(machine.listsDirectory, 'partial'))).toBe(false);
      expect(readIndexFiles(machine)).toEqual(['apt.imbuepackages.com_doorway_release_dists_stable_InRelease']);
    });

    it("asks apt for exactly that version, from the index it read, waiting for dpkg's lock, and never to go back", async () => {
      const machine = makeMachine();

      await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      const installs = readCalls(machine).filter((call) => call.includes(' install ') || call.includes(' download '));
      expect(installs).toEqual([
        `apt-get -o DPkg::Lock::Timeout=5 -o Dpkg::Use-Pty=0 ${scopeOf(machine)} download imbue-doorway=0.2.0`,
        `apt-get -o DPkg::Lock::Timeout=5 -o Dpkg::Use-Pty=0 ${scopeOf(machine)} install -y --download-only imbue-doorway=0.3.0`,
        `apt-get -o DPkg::Lock::Timeout=5 -o Dpkg::Use-Pty=0 ${scopeOf(machine)} install -y imbue-doorway=0.3.0`,
      ]);
    });

    it.each([
      { why: 'another suite than the entry names', served: 'alpha', said: 'is of the suite alpha, and not of beta, which the entry names' },
      { why: 'no InRelease', served: null, said: 'no one InRelease to tell the suite of the index from, where the entry names beta' },
    ])('refuses an index of $why, having downloaded nothing, and says which suites', async ({ served, said }) => {
      const machine = makeMachine();
      if (served === null) {
        tell(machine, 'index-has-no-inrelease');
      } else {
        tell(machine, 'index-suite', served);
      }

      const exit = await runUpdater(machine, 'run', { channel: 'beta', version: '0.3.0' });

      expect(exit.status).toBe(1);
      // The index was refused before anything was listed or downloaded from it.
      expect(stepsOf(readCalls(machine))).toEqual(['configure', 'read']);
      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        activity: 'IDLE',
        last_run: { target_version: '0.3.0', channel: 'beta', outcome: 'FAILED', reason: 'REPOSITORY_REFUSED', is_way_back_kept: false },
      });
      expect(readFileSync(join(machine.stateDirectory, 'last.log'), 'utf-8')).toContain(said);
      expect(isRunUnfinished(machine)).toBe(false);
    });

    it('goes on with an index of the suite the entry names, after the entry was made to name another channel', async () => {
      const machine = makeMachine();

      const exit = await runUpdater(machine, 'run', { channel: 'beta', version: '0.3.0' });

      expect(exit.status).toBe(0);
      expect(readIndexFiles(machine)).toEqual(['apt.imbuepackages.com_doorway_release_dists_beta_InRelease']);
      expect(readState(machine)).toMatchObject({ last_run: { channel: 'beta', outcome: 'UPDATED' } });
    });

    it('has the disk hold what a run cut short by a loss of power is taken up from, before it installs', async () => {
      const machine = makeMachine();
      tell(machine, 'hold-at-install');

      const updater = startUpdater(machine, 'run', UPDATE_TO_NEXT);
      await waitUntil(() => existsSync(join(machine.scenarioDirectory, 'holding-at-install')), 'the install to start');
      const flushed = new Set(
        readRecordedCalls(join(machine.root, 'flushed')).map((path) => path.replace(/\.tmp\.[0-9]+$/, ''))
      );
      untell(machine, 'hold-at-install');
      await updater.exited;

      // Each file before it is renamed into place, and the directory the rename is in.
      expect([...flushed].sort()).toEqual(
        [
          machine.stateDirectory,
          join(machine.stateDirectory, 'health-before'),
          join(machine.stateDirectory, 'previous.fetching', 'imbue-doorway_0.2.0_amd64.deb'),
          join(machine.stateDirectory, 'state.json'),
          join(machine.stateDirectory, 'unfinished'),
        ].sort()
      );
    });

    it.each([
      { ending: 'UPDATED', scenario: null },
      { ending: 'FAILED', scenario: 'install-says' },
    ])(
      'leaves nothing of the doorway among the packages apt keeps, once it has ended as $ending',
      async ({ ending, scenario }) => {
        const machine = makeMachine();
        mkdirSync(machine.archivesDirectory);
        writeFileSync(join(machine.archivesDirectory, 'another-package_1.0_amd64.deb'), '');
        if (scenario !== null) {
          tell(machine, scenario, 'E: Could not get lock /var/lib/dpkg/lock-frontend.\n');
        }
        tell(machine, 'hold-at-install');
        const started = startUpdater(machine, 'run', UPDATE_TO_NEXT);
        await waitUntil(() => existsSync(join(machine.scenarioDirectory, 'holding-at-install')), 'the run to install');
        // apt installs the package from where its download left it.
        expect(readdirSync(machine.archivesDirectory).sort()).toEqual([
          'another-package_1.0_amd64.deb',
          'imbue-doorway_0.3.0_amd64.deb',
        ]);
        untell(machine, 'hold-at-install');

        await started.exited;

        expect(readState(machine)).toMatchObject({ last_run: { outcome: ending } });
        expect(readdirSync(machine.archivesDirectory)).toEqual(['another-package_1.0_amd64.deb']);
      }
    );

    it('runs from a copy of itself, since the package it installs replaces the file it was started from', async () => {
      const machine = makeMachine();
      const updater = readFileSync(machine.updaterPath, 'utf-8');

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(0);
      // What the stand-in for the install left where the updater was.
      expect(readFileSync(machine.updaterPath, 'utf-8')).toBe('exit 97\n');
      expect(readFileSync(join(machine.requestDirectory, 'update.run'), 'utf-8')).toBe(updater);
    });

    it('has the sources entry name the channel of the request before it reads the index, and leaves it naming that channel', async () => {
      const machine = makeMachine();
      tell(machine, 'hold-at-update');

      const updater = startUpdater(machine, 'run', { channel: 'beta', version: '0.3.0' });
      await waitUntil(() => existsSync(join(machine.scenarioDirectory, 'holding-at-update')), 'the run to read the index');
      const entryAtTheRead = readFileSync(machine.sourcesFile, 'utf-8');
      untell(machine, 'hold-at-update');
      await updater.exited;

      expect(entryAtTheRead).toBe(SOURCES_ENTRY.replace('Suites: stable', 'Suites: beta'));
      expect(readFileSync(machine.sourcesFile, 'utf-8')).toBe(entryAtTheRead);
      expect(readdirSync(dirname(machine.sourcesFile))).toEqual(['imbue-doorway.sources']);
      expect(readState(machine)).toMatchObject({ last_run: { channel: 'beta', outcome: 'UPDATED' } });
    });

    it('leaves the sources entry as it is for the channel it already names', async () => {
      const machine = makeMachine();

      await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(readFileSync(machine.sourcesFile, 'utf-8')).toBe(SOURCES_ENTRY);
    });

    it('fails, having changed nothing, for a version the index does not hold', async () => {
      const machine = makeMachine();

      const exit = await runUpdater(machine, 'run', { channel: 'stable', version: '0.4.0' });

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual(['configure', 'read', 'list']);
      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        activity: 'IDLE',
        last_run: { target_version: '0.4.0', outcome: 'FAILED', reason: 'VERSION_NOT_FOUND', is_way_back_kept: false },
      });
      expect(isRunUnfinished(machine)).toBe(false);
    });

    it('fails, having changed nothing, for a version that is not newer than the one installed', async () => {
      const machine = makeMachine();

      const exit = await runUpdater(machine, 'run', { channel: 'stable', version: '0.1.0' });

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual(['configure', 'read', 'list']);
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        last_run: { target_version: '0.1.0', from_version: '0.2.0', outcome: 'FAILED', reason: 'NOT_NEWER' },
      });
    });

    it.each(['0.3.0', '0.4.0'])(
      'does not take a version dpkg holds in part (%s) for one the machine runs, and fails as an install does',
      async (heldInPart) => {
        const machine = makeMachine();
        writeFileSync(join(machine.root, 'installed'), `iF \n${heldInPart}\n`);

        const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

        expect(exit.status).toBe(1);
        expect(stepsOf(readCalls(machine))).toEqual(['configure', 'read', 'list']);
        expect(readInstalled(machine)).toBe(`iF \n${heldInPart}\n`);
        expect(readState(machine)).toMatchObject({
          activity: 'IDLE',
          last_run: { target_version: '0.3.0', outcome: 'FAILED', reason: 'INSTALL_FAILED' },
        });
        expect(isRunUnfinished(machine)).toBe(false);
      }
    );

    it.each([
      {
        said: "Err:1 https://apt.imbuepackages.com/doorway/release stable InRelease\n  Could not resolve 'apt.imbuepackages.com'\nE: Failed to fetch https://apt.imbuepackages.com/doorway/release/dists/stable/InRelease  Could not resolve 'apt.imbuepackages.com'\n",
        reason: 'REPOSITORY_NOT_REACHED',
      },
      {
        said: 'W: GPG error: https://apt.imbuepackages.com/doorway/release stable InRelease: The following signatures were invalid: BADSIG 0123456789ABCDEF Imbue\nE: The repository is not signed.\n',
        reason: 'REPOSITORY_REFUSED',
      },
      { said: 'E: Something apt has never said before.\n', reason: 'REPOSITORY_NOT_REACHED' },
    ])('fails, having changed nothing, when the index cannot be read, and records why ($reason)', async ({ said, reason }) => {
      const machine = makeMachine();
      tell(machine, 'update-says', said);

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual(['configure', 'read']);
      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        activity: 'IDLE',
        last_run: { target_version: '0.3.0', outcome: 'FAILED', reason, is_way_back_kept: false },
      });
      expect(isRunUnfinished(machine)).toBe(false);
    });

    it("reads the index again when another apt holds the lock on the machine's lists, which apt does not wait for", async () => {
      const machine = makeMachine();
      tell(machine, 'update-locked-once');

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(0);
      expect(stepsOf(readCalls(machine))).toEqual(['configure', 'read', ...UPDATED_STEPS.slice(1)]);
      expect(readState(machine)).toMatchObject({ last_run: { outcome: 'UPDATED' } });
    });

    it('fails, having changed nothing, on a machine whose sources entry is gone', async () => {
      const machine = makeMachine();
      rmSync(machine.sourcesFile);

      const exit = await runUpdater(machine, 'run', { channel: 'beta', version: '0.3.0' });

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual(['configure']);
      expect(existsSync(machine.sourcesFile)).toBe(false);
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        last_run: { outcome: 'FAILED', reason: 'REPOSITORY_NOT_REACHED' },
      });
    });

    it('fails, having changed nothing, when the sources entry cannot be made to name the channel', async () => {
      const machine = makeMachine();
      // A directory where the entry is written before it is renamed into place: not even root writes a file over one.
      mkdirSync(`${machine.sourcesFile}.dpkg-tmp`);

      const exit = await runUpdater(machine, 'run', { channel: 'beta', version: '0.3.0' });

      expect(exit.status).toBe(1);
      expect(readFileSync(join(machine.stateDirectory, 'last.log'), 'utf-8')).toContain(
        `${machine.sourcesFile} could not be written`
      );
      expect(readFileSync(machine.sourcesFile, 'utf-8')).toBe(SOURCES_ENTRY);
      expect(stepsOf(readCalls(machine))).toEqual(['configure']);
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        activity: 'IDLE',
        last_run: { outcome: 'FAILED', reason: 'REPOSITORY_NOT_REACHED' },
      });
    });

    it('fails, with the doorway it had still running, when the package does not match its index', async () => {
      const machine = makeMachine();
      tell(machine, 'download-only-says', 'E: Failed to fetch https://apt.imbuepackages.com/x.deb  Hash Sum mismatch\n');

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual([...STEPS_TO_THE_PLAN, 'fetch 0.3.0']);
      expect(readHealth(machine)).toBe('0.2.0 SERVING -\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        last_run: { outcome: 'FAILED', reason: 'REPOSITORY_REFUSED' },
      });
    });

    it('fails, and puts nothing back, when the install fails before it changes anything', async () => {
      const machine = makeMachine();
      tell(machine, 'install-says', 'E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 4242\n');

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual(UPDATED_STEPS);
      expect(readHealth(machine)).toBe('0.2.0 SERVING -\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        last_run: { outcome: 'FAILED', reason: 'INSTALL_FAILED', is_way_back_kept: true },
      });
      expect(readFileSync(join(machine.stateDirectory, 'last.log'), 'utf-8')).toContain('Could not get lock');
    });

    it('puts the previous package back when the install fails part of the way', async () => {
      const machine = makeMachine();
      tell(machine, 'install-leaves-unconfigured');

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual([...UPDATED_STEPS, 'put back']);
      expect(readCalls(machine).at(-1)).toBe(
        'apt-get -o DPkg::Lock::Timeout=5 -o Dpkg::Use-Pty=0 -o Dir::Etc::sourcelist=/dev/null -o Dir::Etc::sourceparts=- ' +
          '-o Dir::Cache::pkgcache= -o Dir::Cache::srcpkgcache= ' +
          `install -y --allow-downgrades --reinstall ${join(machine.stateDirectory, 'previous.deb')}`
      );
      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        activity: 'IDLE',
        last_run: { outcome: 'ROLLED_BACK', reason: 'INSTALL_FAILED', is_way_back_kept: true },
      });
      expect(isRunUnfinished(machine)).toBe(false);
    });

    it('keeps a new doorway that is installed whole when apt fails over another package of the machine', async () => {
      const machine = makeMachine();
      tell(machine, 'another-package-cannot-be-configured');

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(0);
      expect(stepsOf(readCalls(machine))).toEqual(UPDATED_STEPS);
      expect(readInstalled(machine)).toBe('ii \n0.3.0\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.3.0',
        last_run: { outcome: 'UPDATED', reason: null },
      });
    });

    it('ends as gone back when apt fails over another package as it puts the previous one back whole', async () => {
      const machine = makeMachine({ healthAfter: { '0.2.0': '0.2.0 SERVING -' } });
      tell(machine, 'another-package-cannot-be-configured');

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual([...UPDATED_STEPS, 'put back']);
      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        last_run: { outcome: 'ROLLED_BACK', reason: 'NOT_SERVING_AFTER_INSTALL' },
      });
    });

    it('puts the previous package back when the new doorway never says it is up', async () => {
      const machine = makeMachine({ healthAfter: { '0.2.0': '0.2.0 SERVING -' } });

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual([...UPDATED_STEPS, 'put back']);
      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        last_run: {
          target_version: '0.3.0',
          from_version: '0.2.0',
          outcome: 'ROLLED_BACK',
          reason: 'NOT_SERVING_AFTER_INSTALL',
        },
      });
    });

    it('puts the previous package back from the copy it kept, when the repository no longer holds one', async () => {
      const machine = makeMachine({ healthAfter: { '0.2.0': '0.2.0 SERVING -' } });
      // The repository loses the previous version once the run has fetched its copy of it.
      tell(machine, 'hold-at-install');
      const started = startUpdater(machine, 'run', UPDATE_TO_NEXT);
      await waitUntil(() => existsSync(join(machine.scenarioDirectory, 'holding-at-install')), 'the run to install');
      rmSync(join(machine.scenarioDirectory, 'pool', '0.2.0'));
      untell(machine, 'hold-at-install');

      const exit = await started.exited;

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual([...UPDATED_STEPS, 'put back']);
      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readState(machine)).toMatchObject({
        last_run: { outcome: 'ROLLED_BACK', reason: 'NOT_SERVING_AFTER_INSTALL', is_way_back_kept: true },
      });
    });

    it('puts the previous package back when the new doorway serves no agent where the old one did', async () => {
      const machine = makeMachine({
        healthAfter: { '0.2.0': '0.2.0 SERVING -', '0.3.0': '0.3.0 NOT_SERVING GATEWAY_NOT_BUILT' },
      });

      await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readState(machine)).toMatchObject({
        last_run: { outcome: 'ROLLED_BACK', reason: 'NOT_SERVING_AFTER_INSTALL' },
      });
    });

    it('keeps a new doorway that serves no agent where the old one served none either', async () => {
      const machine = makeMachine({
        health: '0.2.0 NOT_SERVING PASSWORD_MISSING',
        healthAfter: { '0.3.0': '0.3.0 NOT_SERVING PASSWORD_MISSING' },
      });

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(0);
      expect(readInstalled(machine)).toBe('ii \n0.3.0\n');
      expect(readState(machine)).toMatchObject({ last_run: { outcome: 'UPDATED', reason: null } });
    });

    it('keeps a new doorway that serves no agent on a machine whose doorway was not running before', async () => {
      const machine = makeMachine({
        health: null,
        healthAfter: { '0.3.0': '0.3.0 NOT_SERVING PASSWORD_MISSING' },
      });

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(0);
      expect(stepsOf(readCalls(machine))).toEqual(UPDATED_STEPS);
      expect(readInstalled(machine)).toBe('ii \n0.3.0\n');
      expect(readState(machine)).toMatchObject({ last_run: { outcome: 'UPDATED', reason: null } });
    });

    it('fails with no way back when the previous package refuses the policy the new doorway left', async () => {
      const machine = makeMachine({ healthAfter: {} });
      tell(machine, 'rollback-says', "this machine's policy is in format 3, and imbue-doorway 0.2.0 knows none later than 2\n");

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual([...UPDATED_STEPS, 'put back']);
      expect(readInstalled(machine)).toBe('ii \n0.3.0\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.3.0',
        activity: 'IDLE',
        last_run: { outcome: 'FAILED', reason: 'NO_WAY_BACK', is_way_back_kept: true },
      });
      expect(isRunUnfinished(machine)).toBe(false);
    });

    it('fails with no way back when the previous doorway does not come up either', async () => {
      const machine = makeMachine({ healthAfter: {} });

      await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readState(machine)).toMatchObject({ last_run: { outcome: 'FAILED', reason: 'NO_WAY_BACK' } });
    });

    it('goes on with no way back from a version the repository does not hold, and says so', async () => {
      const machine = makeMachine({ index: ['0.3.0'], pool: ['0.3.0'] });
      // What an earlier run kept, which is the package of no version this machine could go back to now.
      mkdirSync(machine.stateDirectory);
      writeFileSync(join(machine.stateDirectory, 'previous.deb'), 'package 0.1.0\n');

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(0);
      expect(stepsOf(readCalls(machine))).toEqual(UPDATED_STEPS);
      expect(readPreviousPackage(machine)).toBeNull();
      expect(readState(machine)).toMatchObject({
        installed_version: '0.3.0',
        last_run: { outcome: 'UPDATED', is_way_back_kept: false },
      });
    });

    it.each([
      {
        why: 'the repository could not be reached for it',
        said: 'E: Failed to fetch https://apt.imbuepackages.com/doorway/release/pool/x.deb  Could not connect\n',
        reason: 'REPOSITORY_NOT_REACHED',
      },
      {
        why: 'it does not match its index',
        said: 'E: Failed to fetch https://apt.imbuepackages.com/doorway/release/pool/x.deb  Hash Sum mismatch\n',
        reason: 'REPOSITORY_REFUSED',
      },
      { why: 'it could not be written', said: 'E: Write error - write (28: No space left on device)\n', reason: 'INSTALL_FAILED' },
    ])(
      'fails, having changed nothing, when the package of the version installed is listed and cannot be kept: $why',
      async ({ said, reason }) => {
        const machine = makeMachine();
        tell(machine, 'download-says', said);

        const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

        expect(exit.status).toBe(1);
        expect(stepsOf(readCalls(machine))).toEqual(STEPS_TO_THE_WAY_BACK);
        expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
        expect(readState(machine)).toMatchObject({
          installed_version: '0.2.0',
          activity: 'IDLE',
          last_run: { outcome: 'FAILED', reason, is_way_back_kept: false },
        });
        expect(readPreviousPackage(machine)).toBeNull();
        expect(isRunUnfinished(machine)).toBe(false);
      }
    );

    it('fails with no way back when there is no previous package and the new doorway does not come up', async () => {
      const machine = makeMachine({ index: ['0.3.0'], pool: ['0.3.0'], healthAfter: {} });

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual(UPDATED_STEPS);
      expect(readInstalled(machine)).toBe('ii \n0.3.0\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.3.0',
        last_run: { outcome: 'FAILED', reason: 'NO_WAY_BACK', is_way_back_kept: false },
      });
    });

    it('goes straight to waiting for the doorway when the version asked for is installed, and reads no repository', async () => {
      const machine = makeMachine({ installed: '0.3.0', health: '0.3.0 SERVING -', index: ['0.3.0', '0.4.0'] });

      const exit = await runUpdater(machine, 'run', { channel: 'beta', version: '0.3.0' });

      expect(exit.status).toBe(0);
      expect(stepsOf(readCalls(machine))).toEqual(['configure']);
      expect(readFileSync(machine.sourcesFile, 'utf-8')).toBe(SOURCES_ENTRY);
      expect(readState(machine)).toEqual({
        installed_version: '0.3.0',
        activity: 'IDLE',
        last_run: {
          target_version: '0.3.0',
          from_version: '0.3.0',
          channel: 'beta',
          started_at: expect.stringMatching(TIME_PATTERN),
          finished_at: expect.stringMatching(TIME_PATTERN),
          outcome: 'UPDATED',
          reason: null,
          is_way_back_kept: false,
        },
      });
    });

    it.each([
      // dpkg 1.22, which Debian 13 has, names the program that holds the lock.
      'dpkg: error: dpkg frontend lock was locked by /usr/bin/dpkg process with pid 4242',
      'dpkg: error: dpkg frontend lock was locked by another process with pid 4242',
      'dpkg: error: dpkg status database is locked by another process',
    ])(
      'asks dpkg again to finish what it was in the middle of while another process holds its lock (%s)',
      async (saidOfTheLock) => {
        const machine = makeMachine();
        tell(machine, 'configure-locked-once', `${saidOfTheLock}\n`);

        const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

        expect(exit.status).toBe(0);
        expect(stepsOf(readCalls(machine))).toEqual(['configure', ...UPDATED_STEPS]);
      }
    );

    it.each([
      { channel: 'nightly', version: '0.3.0' },
      { channel: 'stable beta', version: '0.3.0' },
      { channel: 'Stable', version: '0.3.0' },
      { channel: '../stable', version: '0.3.0' },
      { channel: 'stable\nURIs: https://example.com', version: '0.3.0' },
      { channel: 'stable', version: '' },
      { channel: 'stable', version: 'v0.3.0' },
      { channel: 'stable', version: '0.3.0 --allow-downgrades' },
      { channel: 'stable', version: '0.3.0;reboot' },
      { channel: 'stable', version: `0.${'3'.repeat(63)}` },
      { version: '0.3.0' },
      { channel: 'stable' },
    ])('refuses a request that fits no pattern (%j), and writes nothing', async (request) => {
      const machine = makeMachine();

      const exit = await runUpdater(machine, 'run', request);

      expect(exit.status).not.toBe(0);
      expect(existsSync(machine.stateDirectory)).toBe(false);
      expect(readCalls(machine)).toEqual([]);
      expect(readFileSync(machine.sourcesFile, 'utf-8')).toBe(SOURCES_ENTRY);
    });

    it('accepts the longest version a request may name', async () => {
      const version = `0.${'3'.repeat(62)}`;
      const machine = makeMachine({ index: [version], healthAfter: { [version]: `${version} SERVING -` } });

      const exit = await runUpdater(machine, 'run', { channel: 'stable', version });

      expect(version).toHaveLength(64);
      expect(exit.status).toBe(0);
      expect(readState(machine)).toMatchObject({ installed_version: version, last_run: { outcome: 'UPDATED' } });
    });

    it.each(['install', ''])('takes only its own subcommands, and not %j', async (subcommand) => {
      const machine = makeMachine();

      const exit = await runUpdater(machine, subcommand, UPDATE_TO_NEXT);

      expect(exit).toMatchObject({ status: 2, stderr: 'usage: update run|resume\n' });
      expect(readCalls(machine)).toEqual([]);
      expect(existsSync(machine.requestDirectory)).toBe(false);
      expect(existsSync(machine.stateDirectory)).toBe(false);
    });
  });

  describe('giving the doorway what it depends on', () => {
    const BASE = 'apt-get -o DPkg::Lock::Timeout=5 -o Dpkg::Use-Pty=0';

    it("reads the machine's own sources and has apt plan what the version depends on, from the index that was read, before it downloads the doorway's package and installs it", async () => {
      const machine = makeMachine();

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(0);
      const calls = readCalls(machine);
      const shown = calls.findIndex((call) => / show /.test(call));
      expect(calls.slice(shown, shown + 5)).toEqual([
        `apt-cache ${scopeOf(machine)} show imbue-doorway=0.3.0`,
        // The machine's own sources and lists: no entry and no lists directory is named.
        `${BASE} update -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20`,
        `${BASE} satisfy -s --no-install-recommends -- ${USUAL_DEPENDENCIES}`,
        `${BASE} ${scopeOf(machine)} install -y --download-only imbue-doorway=0.3.0`,
        `${BASE} ${scopeOf(machine)} install -y imbue-doorway=0.3.0`,
      ]);
    });

    // apt resolves what the doorway depends on before it downloads its package, from the doorway's index alone.
    it('installs what the machine lacks and upgrades what is too old, and only then downloads and installs the doorway', async () => {
      const machine = makeMachine();
      tell(machine, 'dependencies', 'Pre-Depends: dpkg (>= 1.19)\nDepends: curl, nftables (>= 1.1)\n');
      tell(machine, 'dependencies-plan', PLAN_THAT_INSTALLS);

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(0);
      expect(stepsOf(readCalls(machine))).toEqual([
        ...STEPS_TO_THE_PLAN,
        'fetch dependencies',
        'install dependencies',
        'fetch 0.3.0',
        'install 0.3.0',
      ]);
      // Both of the package's lists of relations, as one, which apt holds to their versions.
      const relations = 'dpkg (>= 1.19),curl, nftables (>= 1.1)';
      expect(readCalls(machine).filter((call) => call.includes(' satisfy '))).toEqual([
        `${BASE} satisfy -s --no-install-recommends -- ${relations}`,
        `${BASE} satisfy -y --download-only --no-install-recommends -- ${relations}`,
        // dpkg has nobody to ask about a configuration file the machine changed, and is told what to do.
        `${BASE} -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold ` +
          `satisfy -y --no-install-recommends -- ${relations}`,
      ]);
      expect(readFileSync(join(machine.root, 'dependencies-installed'), 'utf-8')).toBe(`${relations}\n`);
      expect(readInstalled(machine)).toBe('ii \n0.3.0\n');
      expect(readState(machine)).toMatchObject({ installed_version: '0.3.0', last_run: { outcome: 'UPDATED' } });
      // What apt would do is in the log before it does it.
      const log = readFileSync(join(machine.stateDirectory, 'last.log'), 'utf-8');
      expect(log).toContain('Inst nftables [1.0.6-2] (1.1.3-1 Debian:13.8/stable [amd64])');
      expect(log.indexOf('Inst nftables')).toBeLessThan(log.indexOf('installing what 0.3.0 depends on'));
    });

    it('leaves nothing of what it fetched for the doorway to depend on among the packages apt keeps', async () => {
      const machine = makeMachine();
      tell(machine, 'dependencies-plan', PLAN_THAT_INSTALLS);
      mkdirSync(machine.archivesDirectory);
      writeFileSync(join(machine.archivesDirectory, 'another-package_1.0_amd64.deb'), '');
      // A package whose name begins as one of the fetched ones does, which is none of them.
      writeFileSync(join(machine.archivesDirectory, 'nftables-doc_1.0_all.deb'), '');
      tell(machine, 'hold-at-install');
      const started = startUpdater(machine, 'run', UPDATE_TO_NEXT);
      await waitUntil(() => existsSync(join(machine.scenarioDirectory, 'holding-at-install')), 'the run to install');
      expect(readdirSync(machine.archivesDirectory).sort()).toEqual([
        'another-package_1.0_amd64.deb',
        'imbue-doorway_0.3.0_amd64.deb',
        'libnftables1_1.0_amd64.deb',
        'nftables-doc_1.0_all.deb',
        'nftables_1.0_amd64.deb',
      ]);
      untell(machine, 'hold-at-install');

      await started.exited;

      expect(readdirSync(machine.archivesDirectory).sort()).toEqual([
        'another-package_1.0_amd64.deb',
        'nftables-doc_1.0_all.deb',
      ]);
      expect(readdirSync(machine.stateDirectory).sort()).toEqual(['last.log', 'lock', 'previous.deb', 'state.json']);
    });

    it('asks apt for nothing more on behalf of a version that depends on nothing', async () => {
      const machine = makeMachine();
      tell(machine, 'dependencies', '');

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(0);
      expect(stepsOf(readCalls(machine))).toEqual([
        ...STEPS_TO_THE_WAY_BACK,
        'dependencies',
        'fetch 0.3.0',
        'install 0.3.0',
      ]);
    });

    it.each([
      { why: 'cannot be read', said: "E: Failed to fetch https://example.com/debian/dists/stable/InRelease  Could not resolve 'example.com'\n" },
      { why: 'takes longer than it is given', said: null },
    ])("goes on with the lists the machine holds when one of its own sources $why", async ({ said }) => {
      const machine = makeMachine();
      if (said === null) {
        tell(machine, 'hold-at-refresh');
      } else {
        tell(machine, 'refresh-says', said);
      }
      // Only the read that is held is given a short time, and one long enough for the stand-in to have started.
      const environment: Readonly<Record<string, string>> = said === null ? { DW_UPDATE_NETWORK_SECONDS: '1' } : {};

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT, environment);

      expect(exit.status).toBe(0);
      expect(stepsOf(readCalls(machine))).toEqual(UPDATED_STEPS);
      expect(readState(machine)).toMatchObject({ installed_version: '0.3.0', last_run: { outcome: 'UPDATED' } });
      expect(readFileSync(join(machine.stateDirectory, 'last.log'), 'utf-8')).toContain(
        "the machine's own package lists could not all be read"
      );
    });

    it("reads the machine's own sources again when another apt holds the lock on its lists", async () => {
      const machine = makeMachine();
      tell(machine, 'refresh-locked-once');

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(0);
      expect(stepsOf(readCalls(machine))).toEqual([
        ...STEPS_TO_THE_WAY_BACK,
        'dependencies',
        'refresh',
        'refresh',
        'plan dependencies',
        'fetch 0.3.0',
        'install 0.3.0',
      ]);
      expect(readFileSync(join(machine.stateDirectory, 'last.log'), 'utf-8')).not.toContain(
        "the machine's own package lists could not all be read"
      );
    });

    it.each([
      {
        why: "the machine's sources do not offer it",
        step: 'dependencies-plan',
        said: 'The following packages have unmet dependencies:\n satisfy:command-line : Depends: nftables (>= 9) but 1.1.3-1 is to be installed\nE: Unable to correct problems, you have held broken packages.\n',
        steps: STEPS_TO_THE_PLAN,
        logged: `the machine's sources do not offer what 0.3.0 depends on (${USUAL_DEPENDENCIES})`,
      },
      {
        why: 'it cannot be downloaded',
        step: 'dependencies-download',
        // Words that would name the doorway's own repository as the reason, were this a read of it.
        said: 'E: Failed to fetch https://deb.debian.org/debian/pool/main/n/nftables/nftables_1.1.3-1_amd64.deb  Could not connect\n',
        steps: [...STEPS_TO_THE_PLAN, 'fetch dependencies'],
        logged: 'what 0.3.0 depends on could not be downloaded',
      },
      {
        why: 'it cannot be installed',
        step: 'dependencies-install',
        said: 'E: Sub-process /usr/bin/dpkg returned an error code (1)\n',
        steps: [...STEPS_TO_THE_PLAN, 'fetch dependencies', 'install dependencies'],
        logged: 'what 0.3.0 depends on could not be installed, and the doorway is as it was',
      },
    ])(
      'fails as an install does, with the doorway it had still running, when $why',
      async ({ step, said, steps, logged }) => {
        const machine = makeMachine();
        tell(machine, 'dependencies-plan', PLAN_THAT_INSTALLS);
        tell(machine, `${step}-says`, said);

        const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

        expect(exit.status).toBe(1);
        expect(stepsOf(readCalls(machine))).toEqual(steps);
        expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
        expect(readHealth(machine)).toBe('0.2.0 SERVING -\n');
        expect(readState(machine)).toMatchObject({
          installed_version: '0.2.0',
          activity: 'IDLE',
          last_run: { outcome: 'FAILED', reason: 'INSTALL_FAILED', is_way_back_kept: true },
        });
        const log = readFileSync(join(machine.stateDirectory, 'last.log'), 'utf-8');
        expect(log).toContain(logged);
        expect(log).toContain(said.trimEnd().split('\n').at(-1));
        expect(isRunUnfinished(machine)).toBe(false);
        expect(readdirSync(machine.stateDirectory).sort()).toEqual(['last.log', 'lock', 'previous.deb', 'state.json']);
      }
    );

    it("fails with the doorway it had still running when the doorway's package cannot be downloaded, once what it depends on was installed", async () => {
      const machine = makeMachine();
      tell(machine, 'dependencies-plan', PLAN_THAT_INSTALLS);
      tell(machine, 'download-only-says', 'E: Failed to fetch https://apt.imbuepackages.com/doorway/release/pool/x.deb  Could not connect\n');

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual([
        ...STEPS_TO_THE_PLAN,
        'fetch dependencies',
        'install dependencies',
        'fetch 0.3.0',
      ]);
      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readHealth(machine)).toBe('0.2.0 SERVING -\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        last_run: { outcome: 'FAILED', reason: 'REPOSITORY_NOT_REACHED', is_way_back_kept: true },
      });
      expect(readdirSync(machine.archivesDirectory)).toEqual([]);
    });

    it('fails as an install does when the index does not say what the version depends on', async () => {
      const machine = makeMachine();
      tell(machine, 'dependencies-says', 'E: No packages found\n');

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual([...STEPS_TO_THE_WAY_BACK, 'dependencies']);
      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readState(machine)).toMatchObject({ last_run: { outcome: 'FAILED', reason: 'INSTALL_FAILED' } });
    });

    it.each(PACKAGES_NO_PLAN_MAY_REMOVE)(
      'refuses a plan that would remove %s, which the machine cannot lose, and changes nothing',
      async (name) => {
        const machine = makeMachine();
        tell(machine, 'dependencies-plan', `Remv ${name} [1.0]\n${PLAN_THAT_INSTALLS}`);

        const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

        expect(exit.status).toBe(1);
        expect(stepsOf(readCalls(machine))).toEqual(STEPS_TO_THE_PLAN);
        expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
        expect(readState(machine)).toMatchObject({
          installed_version: '0.2.0',
          last_run: { outcome: 'FAILED', reason: 'INSTALL_FAILED' },
        });
        expect(readFileSync(join(machine.stateDirectory, 'last.log'), 'utf-8')).toContain(
          `giving 0.3.0 what it depends on would remove ${name}, which the machine cannot lose`
        );
      }
    );

    it.each([
      { what: 'with what it installs', plan: `Remv iptables [1.8.9-2]\n${PLAN_THAT_INSTALLS}` },
      { what: 'and installs nothing', plan: 'Remv iptables [1.8.9-2]\n' },
      // A package whose name only begins as that of one the machine cannot lose does.
      { what: 'whose name begins as a kept one does', plan: 'Remv docker-ce-rootless-extras [5:29.6.2-1]\n' },
    ])('carries out a plan that removes another package $what', async ({ plan }) => {
      const machine = makeMachine();
      tell(machine, 'dependencies-plan', plan);

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(0);
      expect(stepsOf(readCalls(machine))).toContain('install dependencies');
      expect(readState(machine)).toMatchObject({ installed_version: '0.3.0', last_run: { outcome: 'UPDATED' } });
    });

    it.each(['dependencies-download', 'dependencies-install'])(
      'leaves, after a cut at %s that a boot takes up, what a run that was never cut short leaves',
      async (step) => {
        const leftByUncut = await leftByAnUncutRun();
        const machine = makeMachine();
        tell(machine, 'dependencies-plan', PLAN_THAT_INSTALLS);
        await runCutShortAt(machine, step);
        expect(readState(machine)).toMatchObject({ activity: 'INSTALLING', last_run: { outcome: null } });

        const exit = await runUpdater(machine, 'resume', readUnfinishedRequest(machine));

        expect(exit.status).toBe(0);
        expect(readFileSync(join(machine.root, 'dependencies-installed'), 'utf-8')).toBe(`${USUAL_DEPENDENCIES}\n`);
        expect(leftBy(machine)).toEqual(leftByUncut);
      }
    );

    it('removes, at the end of a run that was taken up, what the run that was cut short had fetched too', async () => {
      const machine = makeMachine();
      tell(machine, 'dependencies-plan', PLAN_THAT_INSTALLS);
      await runCutShortAt(machine, 'dependencies-install');
      // The install that was cut short had got as far as one of the two packages, so what is left to plan is the other.
      tell(machine, 'dependencies-plan', 'Inst nftables [1.0.6-2] (1.1.3-1 Debian:13.8/stable [amd64])\n');

      const exit = await runUpdater(machine, 'resume', readUnfinishedRequest(machine));

      expect(exit.status).toBe(0);
      expect(readState(machine)).toMatchObject({ installed_version: '0.3.0', last_run: { outcome: 'UPDATED' } });
      expect(readdirSync(machine.archivesDirectory)).toEqual([]);
      expect(readdirSync(machine.stateDirectory).sort()).toEqual(['last.log', 'lock', 'previous.deb', 'state.json']);
    });
  });

  describe('holding a run to the time it has', () => {
    const THE_START = 1_000_000;

    it.each([
      { what: 'the read of the index', step: 'update', steps: ['configure', 'read'] },
      { what: 'the download of the package to go back to', step: 'download', steps: STEPS_TO_THE_WAY_BACK },
      { what: "the download of the doorway's package", step: 'download-only', steps: [...STEPS_TO_THE_PLAN, 'fetch 0.3.0'] },
    ])('ends $what once the time to get ready is up, and fails with the doorway as it was', async ({ step, steps }) => {
      const machine = makeMachine();
      tell(machine, `hold-at-${step}`);
      // The step that is held is reached with the whole of the two seconds the run has.
      stopClockAt(machine, THE_START);

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT, { DW_UPDATE_PREPARE_SECONDS: '2' });

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual(steps);
      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readHealth(machine)).toBe('0.2.0 SERVING -\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        activity: 'IDLE',
        last_run: { target_version: '0.3.0', outcome: 'FAILED', reason: 'REPOSITORY_NOT_REACHED' },
      });
      expect(isRunUnfinished(machine)).toBe(false);
      expect(readFileSync(join(machine.stateDirectory, 'last.log'), 'utf-8')).toContain('apt was ended after 2 seconds');
    });

    it('downloads and installs nothing for the doorway to depend on once the time to get ready is up', async () => {
      const machine = makeMachine();
      tell(machine, 'dependencies-plan', PLAN_THAT_INSTALLS);
      tell(machine, 'hold-at-dependencies-plan');
      stopClockAt(machine, THE_START);

      const updater = startUpdater(machine, 'run', UPDATE_TO_NEXT, { DW_UPDATE_PREPARE_SECONDS: '60' });
      await waitUntil(
        () => existsSync(join(machine.scenarioDirectory, 'holding-at-dependencies-plan')),
        'the run to plan what the doorway depends on'
      );
      // The time is up while apt makes its plan, which reads nothing.
      stopClockAt(machine, THE_START + 60);
      untell(machine, 'hold-at-dependencies-plan');
      const exit = await updater.exited;

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual(STEPS_TO_THE_PLAN);
      expect(existsSync(join(machine.root, 'dependencies-installed'))).toBe(false);
      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        last_run: { outcome: 'FAILED', reason: 'INSTALL_FAILED', is_way_back_kept: true },
      });
      expect(readFileSync(join(machine.stateDirectory, 'last.log'), 'utf-8')).toContain('apt was not run');
    });

    it("waits for dpkg's lock no longer than the run has left to get ready, to install what the doorway depends on", async () => {
      const machine = makeMachine();
      tell(machine, 'dependencies-plan', PLAN_THAT_INSTALLS);
      // Each step is reached with the whole of the thirty seconds the run has.
      stopClockAt(machine, THE_START);

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT, {
        DW_UPDATE_DPKG_LOCK_SECONDS: '60',
        DW_UPDATE_PREPARE_SECONDS: '30',
      });

      expect(exit.status).toBe(0);
      const calls = readCalls(machine);
      const steps = stepsOf(calls);
      expect(calls[steps.indexOf('install dependencies')]).toMatch(/^apt-get -o DPkg::Lock::Timeout=30 /);
      // The install of the doorway has longer, and waits for as long as apt waits for the lock.
      expect(calls[steps.indexOf('install 0.3.0')]).toMatch(/^apt-get -o DPkg::Lock::Timeout=60 /);
      expect(readState(machine)).toMatchObject({ installed_version: '0.3.0', last_run: { outcome: 'UPDATED' } });
    });

    it("waits for dpkg's lock no longer than the run has left to install the doorway by, and still waits for it to put the previous package back", async () => {
      // The doorway of 0.3.0 never says it is up, so the run goes back.
      const machine = makeMachine({ healthAfter: { '0.2.0': '0.2.0 SERVING -' } });

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT, {
        DW_UPDATE_INSTALL_BY_SECONDS: '0',
        DW_UPDATE_ROLLBACK_LOCK_SECONDS: '3',
      });

      expect(exit.status).toBe(1);
      const calls = readCalls(machine);
      expect(stepsOf(calls)).toEqual([...UPDATED_STEPS, 'put back']);
      expect(calls.at(-2)).toMatch(/^apt-get -o DPkg::Lock::Timeout=0 .* install -y imbue-doorway=0\.3\.0$/);
      expect(calls.at(-1)).toMatch(/^apt-get -o DPkg::Lock::Timeout=3 .* install -y --allow-downgrades --reinstall \//);
      expect(readState(machine)).toMatchObject({
        installed_version: '0.2.0',
        last_run: { outcome: 'ROLLED_BACK', reason: 'NOT_SERVING_AFTER_INSTALL' },
      });
    });
  });

  describe('taking up a run that was cut short', () => {
    it.each([
      'configure',
      'update',
      'download-only',
      'download',
      'dependencies',
      'refresh',
      'dependencies-plan',
      'install',
      'install-done',
    ])(
      'leaves, after a cut at %s that a boot takes up, what a run that was never cut short leaves',
      async (step) => {
        const leftByUncut = await leftByAnUncutRun();
        const machine = makeMachine();
        await runCutShortAt(machine, step);

        // What the unit of a boot runs, with the request the mark holds.
        const exit = await runUpdater(machine, 'resume', readUnfinishedRequest(machine));

        expect(exit.status).toBe(0);
        expect(existsSync(join(machine.requestDirectory, 'update.resume'))).toBe(true);
        expect(leftBy(machine)).toEqual(leftByUncut);
        expect(readState(machine)).toMatchObject({ last_run: { outcome: 'UPDATED', from_version: '0.2.0' } });
      }
    );

    it('keeps the time the run started at, and adds to its log', async () => {
      const machine = makeMachine();
      await runCutShortAt(machine, 'install');
      const startedAt = readState(machine).last_run?.started_at;
      expect(readState(machine)).toMatchObject({ activity: 'INSTALLING', last_run: { outcome: null } });

      await runUpdater(machine, 'run', readUnfinishedRequest(machine));

      expect(startedAt).toMatch(TIME_PATTERN);
      expect(readState(machine).last_run?.started_at).toBe(startedAt);
      const log = readFileSync(join(machine.stateDirectory, 'last.log'), 'utf-8');
      expect(log).toContain('updating from 0.2.0 to 0.3.0 on stable');
      expect(log).toContain('taking up the update to 0.3.0 again');
    });

    it('finishes an install that was cut after its package was unpacked, and waits for its doorway', async () => {
      const machine = makeMachine();
      tell(machine, 'install-leaves-unconfigured');
      await runCutShortAt(machine, 'install-unconfigured');
      expect(readInstalled(machine)).toBe('iF \n0.3.0\n');
      tell(machine, 'configure-finishes');

      const exit = await runUpdater(machine, 'run', readUnfinishedRequest(machine));

      expect(exit.status).toBe(0);
      // dpkg finished the install, so apt was asked for nothing more.
      expect(stepsOf(readCalls(machine))).toEqual([...UPDATED_STEPS, 'configure']);
      expect(readInstalled(machine)).toBe('ii \n0.3.0\n');
      expect(readState(machine)).toMatchObject({
        installed_version: '0.3.0',
        last_run: { outcome: 'UPDATED', from_version: '0.2.0', is_way_back_kept: true },
      });
    });

    it('puts the previous package back when the install that was cut cannot be finished', async () => {
      const machine = makeMachine();
      tell(machine, 'install-leaves-unconfigured');
      await runCutShortAt(machine, 'install-unconfigured');

      const exit = await runUpdater(machine, 'run', readUnfinishedRequest(machine));

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual([...UPDATED_STEPS, 'configure', 'put back']);
      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readState(machine)).toMatchObject({ last_run: { outcome: 'ROLLED_BACK', reason: 'INSTALL_FAILED' } });
    });

    it('installs the previous package again after a cut while the new one was being unpacked', async () => {
      const machine = makeMachine();
      tell(machine, 'unpack-is-cut-short');
      await runCutShortAt(machine, 'install-half-unpacked');
      expect(readInstalled(machine)).toBe('iHR \n0.2.0\n');
      // The boot starts the doorway of the files that are there, which are still the previous version's.
      writeFileSync(machine.healthFile, '0.2.0 SERVING -\n');

      const exit = await runUpdater(machine, 'run', readUnfinishedRequest(machine));

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual([...UPDATED_STEPS, 'configure', 'put back']);
      // dpkg holds the previous version whole again, and not only a doorway of it that answers.
      expect(readInstalled(machine)).toBe('ii \n0.2.0\n');
      expect(readState(machine)).toMatchObject({ last_run: { outcome: 'ROLLED_BACK', reason: 'INSTALL_FAILED' } });
    });

    it.each(['rollback', 'rollback-done'])(
      'goes on putting the previous package back after a cut at %s, and does not install the new one again',
      async (step) => {
        const healthAfter = { '0.2.0': '0.2.0 SERVING -' };
        const leftByUncut = await leftByAnUncutRun({ healthAfter });
        const machine = makeMachine({ healthAfter });
        await runCutShortAt(machine, step);
        expect(readState(machine)).toMatchObject({
          activity: 'ROLLING_BACK',
          last_run: { outcome: null, reason: 'NOT_SERVING_AFTER_INSTALL' },
        });

        const exit = await runUpdater(machine, 'run', readUnfinishedRequest(machine));

        expect(exit.status).toBe(1);
        expect(stepsOf(readCalls(machine))).toEqual([...UPDATED_STEPS, 'put back', 'configure', 'put back']);
        expect(leftBy(machine)).toEqual(leftByUncut);
        expect(readState(machine)).toMatchObject({
          last_run: { outcome: 'ROLLED_BACK', reason: 'NOT_SERVING_AFTER_INSTALL' },
        });
      }
    );

    it('waits for the new doorway again after a cut while it waited, and then puts the previous package back', async () => {
      const healthAfter = { '0.2.0': '0.2.0 SERVING -' };
      const leftByUncut = await leftByAnUncutRun({ healthAfter });
      const machine = makeMachine({ healthAfter });
      const started = startUpdater(machine, 'run', UPDATE_TO_NEXT, { DW_UPDATE_VERIFY_SECONDS: '60' });
      await waitUntil(
        () => existsSync(statePathOf(machine)) && readState(machine).activity === 'VERIFYING',
        'the run to wait for the new doorway'
      );
      process.kill(-started.processGroup, 'SIGKILL');
      expect((await started.exited).signal).toBe('SIGKILL');

      const exit = await runUpdater(machine, 'run', readUnfinishedRequest(machine));

      expect(exit.status).toBe(1);
      expect(stepsOf(readCalls(machine))).toEqual([...UPDATED_STEPS, 'configure', 'put back']);
      expect(leftBy(machine)).toEqual(leftByUncut);
    });

    it('finds, at a boot, a run ended whose outcome was recorded before the cut, and does nothing more', async () => {
      const machine = makeMachine({ healthAfter: { '0.2.0': '0.2.0 SERVING -' } });
      await runUpdater(machine, 'run', UPDATE_TO_NEXT);
      const left = leftBy(machine);
      const calls = readCalls(machine);
      leaveMarkOfEndedRun(machine);

      const exit = await runUpdater(machine, 'resume', UPDATE_TO_NEXT);

      expect(exit.status).toBe(0);
      expect(readCalls(machine)).toEqual(calls);
      expect(leftBy(machine)).toEqual(left);
      expect(readState(machine)).toMatchObject({ last_run: { outcome: 'ROLLED_BACK' } });
    });

    it('makes a new run of a start for the request of a run that ended and whose mark was left', async () => {
      const machine = makeMachine({ healthAfter: { '0.2.0': '0.2.0 SERVING -' } });
      await runUpdater(machine, 'run', UPDATE_TO_NEXT);
      expect(readState(machine)).toMatchObject({ last_run: { outcome: 'ROLLED_BACK' } });
      const callCount = readCalls(machine).length;
      leaveMarkOfEndedRun(machine);
      writeFileSync(join(machine.scenarioDirectory, 'health-after', '0.3.0'), '0.3.0 SERVING -\n');

      const exit = await runUpdater(machine, 'run', UPDATE_TO_NEXT);

      expect(exit.status).toBe(0);
      expect(stepsOf(readCalls(machine).slice(callCount))).toEqual(UPDATED_STEPS);
      expect(readInstalled(machine)).toBe('ii \n0.3.0\n');
      expect(readState(machine)).toMatchObject({ last_run: { target_version: '0.3.0', outcome: 'UPDATED' } });
      expect(isRunUnfinished(machine)).toBe(false);
      const log = readFileSync(join(machine.stateDirectory, 'last.log'), 'utf-8');
      expect(log).not.toContain('taking up the update');
    });

    it('starts afresh for another version than the one left unfinished', async () => {
      const versions = [...USUAL_VERSIONS, '0.4.0'];
      const machine = makeMachine({
        index: versions,
        pool: versions,
        healthAfter: { '0.4.0': '0.4.0 SERVING -' },
      });
      await runCutShortAt(machine, 'download-only');

      const exit = await runUpdater(machine, 'run', { channel: 'stable', version: '0.4.0' });

      expect(exit.status).toBe(0);
      expect(readInstalled(machine)).toBe('ii \n0.4.0\n');
      expect(readState(machine)).toMatchObject({
        last_run: { target_version: '0.4.0', from_version: '0.2.0', outcome: 'UPDATED' },
      });
      expect(isRunUnfinished(machine)).toBe(false);
    });

    it('takes up nothing of a state it cannot read back whole, and starts afresh', async () => {
      const machine = makeMachine();
      await runCutShortAt(machine, 'download-only');
      // One member to a line, as the updater writes the file and reads it back, with a start that is no time.
      const cut = readFileSync(statePathOf(machine), 'utf-8');
      writeFileSync(statePathOf(machine), cut.replace(/"started_at": "[^"]*"/, '"started_at": "some time ago"'));

      const exit = await runUpdater(machine, 'run', readUnfinishedRequest(machine));

      expect(exit.status).toBe(0);
      expect(readState(machine)).toMatchObject({
        installed_version: '0.3.0',
        last_run: { target_version: '0.3.0', started_at: expect.stringMatching(TIME_PATTERN) as string, outcome: 'UPDATED' },
      });
      expect(readFileSync(join(machine.stateDirectory, 'last.log'), 'utf-8')).not.toContain('taking up the update');
    });
  });

  describe('with another start of it under way', () => {
    it('runs one of two updates that are started at once', async () => {
      const machine = makeMachine();
      tell(machine, 'hold-at-update');
      const first = startUpdater(machine, 'run', UPDATE_TO_NEXT);
      await waitUntil(() => existsSync(join(machine.scenarioDirectory, 'holding-at-update')), 'the first run to read the index');

      const second = await runUpdater(machine, 'run', UPDATE_TO_NEXT);
      untell(machine, 'hold-at-update');
      const firstExit = await first.exited;

      expect(second.status).toBe(0);
      expect(second.stdout).toContain('an update is under way');
      expect(firstExit.status).toBe(0);
      expect(stepsOf(readCalls(machine))).toEqual(UPDATED_STEPS);
      expect(readState(machine)).toMatchObject({ installed_version: '0.3.0', last_run: { outcome: 'UPDATED' } });
    });
  });
});
