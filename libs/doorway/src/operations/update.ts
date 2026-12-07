import { closeSync, fstatSync, openSync, readFileSync, readSync, statSync } from 'node:fs';
import { join } from 'node:path';

import { DoorwayError } from '../errors.js';
import type { Logger } from '../logging.js';
import { ensureOwnerOnlyDirectory, writeFileAtomically } from '../machine/files.js';
import { isJsonObject, memberOf, parseJson, type JsonObject, type JsonValue } from '../policy/json.js';
import { AgentRequestError } from '../requests/checks.js';
import { SerialQueue } from '../serialQueue.js';
import type { UpdateHost } from './host.js';
import type { Operation } from './route.js';
import {
  UPDATE_CHANNELS,
  UPDATE_VERSION_PATTERN,
  type MachineUpdate,
  type MachineUpdateRun,
  type UpdateActivity,
  type UpdateChannel,
  type UpdateStartBody,
} from './types.js';

/**
 * The update of a machine's own doorway: what an agent in the workspace
 * starts and reads on the agent side, and what the owner reads. The design is
 * specs/web-desktop-consolidation/phase_10_machine_update.md.
 *
 * The doorway installs nothing. A run is a unit of the updater, which the
 * package ships: the doorway writes what the unit is to do into a file,
 * starts the unit, and reads what the updater then writes of itself.
 */

/** What the updater writes into its state directory, and the doorway reads. */
const STATE_FILENAME = 'state.json';
const UNFINISHED_FILENAME = 'unfinished';
const LOG_FILENAME = 'last.log';
/** What the doorway writes into the request directory, which systemd reads as the unit's environment. */
const RUN_REQUEST_FILENAME = 'request.env';

const LOG_TAIL_LIMIT_BYTES = 8 * 1024;
const MILLISECONDS_PER_MINUTE = 60_000;
/** How long after it was started, or last taken up, a run that is still unfinished reads as stalled. */
export const RUN_STALL_MILLISECONDS = 10 * MILLISECONDS_PER_MINUTE;
/** How long a run whose unit was started is shown as under way before the updater's state names it. */
const START_SHOWN_MILLISECONDS = 2 * MILLISECONDS_PER_MINUTE;

const FIRST_RUN_ACTIVITY: UpdateActivity = 'DOWNLOADING';
const RUN_ACTIVITIES: ReadonlySet<string> = new Set<UpdateActivity>([
  'DOWNLOADING',
  'INSTALLING',
  'VERIFYING',
  'ROLLING_BACK',
]);

/** One run, as the updater's state holds it. */
type UpdaterRun = Omit<MachineUpdateRun, 'log_tail'>;

/** The updater's state, without the version it says is installed: the doorway answers its own. */
interface UpdaterState {
  readonly activity: string;
  readonly last_run: UpdaterRun | null;
}

const NEVER_UPDATED: UpdaterState = { activity: 'IDLE', last_run: null };

/** The state file holds JSON that is not a state. */
class UnreadableStateError extends DoorwayError {}

function isText(value: JsonValue | undefined): value is string {
  return typeof value === 'string';
}

function isTextOrNull(value: JsonValue | undefined): value is string | null {
  return value === null || typeof value === 'string';
}

function isFlag(value: JsonValue | undefined): value is boolean {
  return typeof value === 'boolean';
}

function requireMember<T extends JsonValue>(
  object: JsonObject,
  key: string,
  isExpected: (value: JsonValue | undefined) => value is T
): T {
  const value = memberOf(object, key);
  if (!isExpected(value)) {
    throw new UnreadableStateError(`its ${key} is not what an updater writes`);
  }
  return value;
}

function runOf(value: JsonValue | undefined): UpdaterRun | null {
  if (value === null) {
    return null;
  }
  if (!isJsonObject(value)) {
    throw new UnreadableStateError('its last_run is neither a run nor null');
  }
  return {
    target_version: requireMember(value, 'target_version', isText),
    from_version: requireMember(value, 'from_version', isText),
    channel: requireMember(value, 'channel', isText),
    started_at: requireMember(value, 'started_at', isText),
    finished_at: requireMember(value, 'finished_at', isTextOrNull),
    outcome: requireMember(value, 'outcome', isTextOrNull),
    reason: requireMember(value, 'reason', isTextOrNull),
    is_way_back_kept: requireMember(value, 'is_way_back_kept', isFlag),
  };
}

/**
 * The state a text holds. A word is taken as it is, known or not: a later
 * updater may write one this build has no name for. Throws
 * `UnreadableStateError` and `SyntaxError` for a text that holds no state.
 */
function stateOf(text: string): UpdaterState {
  const parsed = parseJson(text);
  if (!isJsonObject(parsed)) {
    throw new UnreadableStateError('it is not one JSON object');
  }
  return {
    activity: requireMember(parsed, 'activity', isText),
    last_run: runOf(memberOf(parsed, 'last_run')),
  };
}

function isMissingFile(error: unknown): boolean {
  return typeof error === 'object' && error !== null && 'code' in error && error.code === 'ENOENT';
}

/** When a file was last written, or null for one that is not there. */
function readWrittenAtMilliseconds(path: string): number | null {
  try {
    return statSync(path).mtimeMs;
  } catch (error) {
    if (isMissingFile(error)) {
      return null;
    }
    throw error;
  }
}

/** The end of a file's text, at most `limitBytes` of it, and nothing for a file that is not there. */
function readTail(path: string, limitBytes: number): string {
  let descriptor: number;
  try {
    descriptor = openSync(path, 'r');
  } catch (error) {
    if (isMissingFile(error)) {
      return '';
    }
    throw error;
  }
  try {
    const sizeBytes = fstatSync(descriptor).size;
    const buffer = Buffer.alloc(Math.min(sizeBytes, limitBytes));
    const readBytes = readSync(descriptor, buffer, 0, buffer.length, sizeBytes - buffer.length);
    let start = 0;
    if (sizeBytes > buffer.length) {
      // The cut may fall inside a character, whose last bytes alone are no text.
      while (start < readBytes && ((buffer[start] ?? 0) & 0xc0) === 0x80) {
        start += 1;
      }
    }
    return buffer.subarray(start, readBytes).toString('utf-8');
  } finally {
    closeSync(descriptor);
  }
}

/** A time as the updater writes one: ISO 8601 in UTC, to the second. */
function timeTextOf(milliseconds: number): string {
  return new Date(milliseconds).toISOString().replace(/\.[0-9]{3}Z$/, 'Z');
}

/**
 * A run's unit this doorway started, kept for as long as the updater's state
 * does not yet say what the doorway knows: the unit is started without
 * waiting for it, so the state names the run only some moments later.
 */
interface StartedRun {
  readonly channel: UpdateChannel;
  readonly version: string;
  readonly startedAtMilliseconds: number;
  /** The run the state named when the unit was started, or null when it named none. */
  readonly runNamedBefore: string | null;
  /** Whether the unit was started to take up a run that had stalled, which the state names already. */
  readonly isResumed: boolean;
}

/** A run that is under way, as far as the machine's files and this doorway's own starts say. */
interface RunUnderWay {
  /** The version it installs, or null when nothing says which. */
  readonly version: string | null;
  /** The channel it was started with, or null when nothing says which. */
  readonly channel: string | null;
  readonly isStalled: boolean;
}

interface UpdateLook {
  readonly update: MachineUpdate;
  readonly runUnderWay: RunUnderWay | null;
  /** The run the updater's state names, or null when it names none. */
  readonly namedRun: string | null;
}

/**
 * What tells the run a state names from the one it named before: the version
 * it installs and when it started. The updater writes a time to the second,
 * and a run that fails at once can be followed by another within one.
 */
function nameOfRun(run: UpdaterRun | null): string | null {
  return run === null ? null : `${run.target_version} ${run.started_at}`;
}

/** The channel a word names, or nothing for a word that names none. */
function channelNamed(named: string | null): UpdateChannel | undefined {
  return UPDATE_CHANNELS.find((candidate) => candidate === named);
}

/**
 * The request a stalled run was started with, or nothing for a run that has
 * not stalled and for one whose state names no channel and version a request
 * holds. The state is held to the patterns a caller's start is, since this is
 * written where the updater's unit reads it.
 */
function requestOfStalledRun(run: RunUnderWay): UpdateStartBody | undefined {
  const channel = channelNamed(run.channel);
  if (!run.isStalled || channel === undefined || run.version === null || !UPDATE_VERSION_PATTERN.test(run.version)) {
    return undefined;
  }
  return { channel, version: run.version };
}

function invalidBody(detail: string): AgentRequestError {
  return new AgentRequestError(400, `Invalid request body: ${detail}`);
}

/**
 * What a start is to install, from the body an agent sent. Each of the two
 * values is held to its pattern here, before anything is written where the
 * updater reads it. Throws `AgentRequestError` for a body that names anything
 * else.
 */
function readStartBody(body: JsonValue): UpdateStartBody {
  if (!isJsonObject(body)) {
    throw invalidBody('expected a JSON object.');
  }
  const unknown = Object.keys(body).filter((key) => key !== 'channel' && key !== 'version');
  if (unknown.length > 0) {
    throw invalidBody(`unknown field(s): ${unknown.map((key) => `'${key}'`).join(', ')}.`);
  }
  const named = memberOf(body, 'channel');
  const channel = typeof named === 'string' ? channelNamed(named) : undefined;
  if (channel === undefined) {
    throw invalidBody(`'channel' is required and must be one of ${UPDATE_CHANNELS.join(', ')}.`);
  }
  const version = memberOf(body, 'version');
  if (typeof version !== 'string' || !UPDATE_VERSION_PATTERN.test(version)) {
    throw invalidBody(
      "'version' is required and must be a digit followed by at most 63 letters, digits, '.', '+', '~' and '-'."
    );
  }
  return { channel, version };
}

/** What a machine's doorway knows of its own update, and how an agent starts one. */
export class MachineUpdater {
  private readonly host: UpdateHost;
  private readonly logger: Logger;
  /** The turns of the starts: two that arrive together decide one after the other. */
  private readonly starts = new SerialQueue();
  private startedRun: StartedRun | null = null;
  private unreadableStateText: string | null = null;

  constructor(host: UpdateHost, logger: Logger) {
    this.host = host;
    this.logger = logger;
  }

  read(): MachineUpdate {
    return this.look(Date.now()).update;
  }

  /**
   * Start the run that installs the version `body` names, unless one is
   * under way or the version is the one installed, and answer how the update
   * then stands. A second start for the version a run is under way for
   * answers as the first did and starts nothing, so a start may be sent twice.
   * A stalled run is taken up again by a start for its version, which the
   * updater carries on from where it stopped. The updater carries on only the
   * request a run was started with, so that start is written with the run's
   * own channel, whichever one the caller named. A stalled run whose state
   * names no version, or no channel and version a start may name, is no run
   * to wait for: the updater reads such a state as no run, and any start
   * takes its place.
   * A start for another version than a stalled run's is refused, and takes
   * that run up first: a workspace's update sends no start for the version
   * its machine runs, and a later release names another, so a start for the
   * stalled run's own version need never come, and every later start would
   * be refused as this one is.
   *
   * Throws `AgentRequestError` for a body that does not name a channel and a
   * version, with nothing written, and for a start while a run for another
   * version is under way.
   */
  async start(body: JsonValue): Promise<MachineUpdate> {
    const { channel, version } = readStartBody(body);
    return this.starts.run(async () => {
      const nowMilliseconds = Date.now();
      const { update, runUnderWay, namedRun } = this.look(nowMilliseconds);
      const isUnderWayForVersion = runUnderWay !== null && runUnderWay.version === version;
      if (isUnderWayForVersion && !runUnderWay.isStalled) {
        return update;
      }
      if (!isUnderWayForVersion) {
        if (version === this.host.packageVersion) {
          return update;
        }
        if (runUnderWay !== null) {
          const stalled = requestOfStalledRun(runUnderWay);
          if (!runUnderWay.isStalled || stalled !== undefined) {
            if (stalled !== undefined) {
              await this.startUnit(stalled.channel, stalled.version, namedRun, true, nowMilliseconds);
            }
            throw new AgentRequestError(
              409,
              runUnderWay.version === null
                ? 'The machine is in the middle of an update, which another does not replace.'
                : `The machine is in the middle of an update to ${runUnderWay.version}, which another does not replace.`
            );
          }
        }
      }
      const requestChannel = isUnderWayForVersion ? (channelNamed(runUnderWay.channel) ?? channel) : channel;
      await this.startUnit(requestChannel, version, namedRun, isUnderWayForVersion, nowMilliseconds);
      return this.look(Date.now()).update;
    });
  }

  /** Write what the unit is to do, start it, and keep what this doorway then knows of the run. */
  private async startUnit(
    channel: UpdateChannel,
    version: string,
    runNamedBefore: string | null,
    isResumed: boolean,
    nowMilliseconds: number
  ): Promise<void> {
    this.writeRequest([`DOORWAY_UPDATE_CHANNEL=${channel}`, `DOORWAY_UPDATE_VERSION=${version}`]);
    await this.host.unit.start();
    this.startedRun = { channel, version, startedAtMilliseconds: nowMilliseconds, runNamedBefore, isResumed };
  }

  /** Publish what the unit is to do, whole, where only root reads it. The caller held each line to its pattern. */
  private writeRequest(lines: readonly string[]): void {
    ensureOwnerOnlyDirectory(this.host.requestDirectory);
    writeFileAtomically(join(this.host.requestDirectory, RUN_REQUEST_FILENAME), `${lines.join('\n')}\n`);
  }

  /**
   * The updater's state, or null on a machine that has none. A file that
   * holds no state is answered as none: the next run writes one.
   */
  private readState(): UpdaterState | null {
    const path = join(this.host.stateDirectory, STATE_FILENAME);
    let text: string;
    try {
      text = readFileSync(path, 'utf-8');
    } catch (error) {
      if (isMissingFile(error)) {
        return null;
      }
      throw error;
    }
    try {
      return stateOf(text);
    } catch (error) {
      if (!(error instanceof UnreadableStateError || error instanceof SyntaxError)) {
        throw error;
      }
      // An update that waits for its machine reads the state every two seconds, so one that cannot be
      // read is reported once.
      if (this.unreadableStateText !== text) {
        this.unreadableStateText = text;
        this.logger.warning(
          `The state of the doorway's updater at ${path} cannot be read, and is answered as none: ` +
            (error instanceof UnreadableStateError ? error.message : 'it is not JSON')
        );
      }
      return null;
    }
  }

  /**
   * The start this doorway still knows more of than the updater's state
   * says, or null. A run that was started is shown until the state names a
   * run other than the one it named before, and one that was taken up again
   * is remembered until it ends. Each is forgotten after a while whatever the
   * state says, so that a unit that never ran is not shown as a run for good.
   */
  private heldStart(namedRun: string | null, isRunUnfinished: boolean, nowMilliseconds: number): StartedRun | null {
    const started = this.startedRun;
    if (started === null) {
      return null;
    }
    const heldMilliseconds = nowMilliseconds - started.startedAtMilliseconds;
    const isHeld = started.isResumed
      ? isRunUnfinished && heldMilliseconds <= RUN_STALL_MILLISECONDS
      : namedRun === started.runNamedBefore && heldMilliseconds <= START_SHOWN_MILLISECONDS;
    if (!isHeld) {
      this.startedRun = null;
      return null;
    }
    return started;
  }

  /**
   * What the machine holds of its doorway's update at `nowMilliseconds`. The
   * updater's own word for what it is doing is believed only as far as the
   * machine bears it out: a run is under way exactly while its mark is
   * there and the state records no outcome of its last run, whatever a state
   * says that an updater did not live to correct. The updater records a
   * run's outcome before it removes the run's mark, so a mark beside an
   * outcome is one of a run that ended, which an updater did not live to
   * remove.
   *
   * A run that is under way and that nothing has moved for a while has
   * stalled. The updater writes the mark again each time it takes a run up,
   * as after a boot, and keeps the time the run first started, so a run is as
   * old as the latest of that time, its mark, and this doorway's own start of
   * its unit. A run the state names no start of is as old as its mark.
   */
  private look(nowMilliseconds: number): UpdateLook {
    const state = this.readState() ?? NEVER_UPDATED;
    const hasLastRunEnded = state.last_run !== null && state.last_run.outcome !== null;
    const markedAtMilliseconds = hasLastRunEnded
      ? null
      : readWrittenAtMilliseconds(join(this.host.stateDirectory, UNFINISHED_FILENAME));
    const isRunUnfinished = markedAtMilliseconds !== null;
    const startOfNamedRun = state.last_run?.started_at ?? null;
    const namedRun = nameOfRun(state.last_run);
    const held = this.heldStart(namedRun, isRunUnfinished, nowMilliseconds);
    const installedVersion = this.host.packageVersion;

    if (held !== null && !held.isResumed) {
      return {
        update: {
          installed_version: installedVersion,
          activity: FIRST_RUN_ACTIVITY,
          last_run: {
            target_version: held.version,
            from_version: installedVersion,
            channel: held.channel,
            started_at: timeTextOf(held.startedAtMilliseconds),
            finished_at: null,
            outcome: null,
            reason: null,
            is_way_back_kept: false,
            log_tail: '',
          },
        },
        runUnderWay: { version: held.version, channel: held.channel, isStalled: false },
        namedRun,
      };
    }

    let activity = state.activity;
    if (markedAtMilliseconds !== null) {
      const startedAtMilliseconds = startOfNamedRun === null ? Number.NaN : Date.parse(startOfNamedRun);
      const lastMovedAtMilliseconds = Number.isNaN(startedAtMilliseconds)
        ? markedAtMilliseconds
        : Math.max(startedAtMilliseconds, markedAtMilliseconds);
      if (held === null && nowMilliseconds - lastMovedAtMilliseconds > RUN_STALL_MILLISECONDS) {
        activity = 'STALLED';
      }
    } else if (RUN_ACTIVITIES.has(activity)) {
      activity = 'IDLE';
    }
    return {
      update: {
        installed_version: installedVersion,
        activity,
        last_run:
          state.last_run === null
            ? null
            : {
                ...state.last_run,
                log_tail: readTail(join(this.host.stateDirectory, LOG_FILENAME), LOG_TAIL_LIMIT_BYTES),
              },
      },
      runUnderWay: isRunUnfinished
        ? {
            version: state.last_run?.target_version ?? null,
            channel: state.last_run?.channel ?? null,
            isStalled: activity === 'STALLED',
          }
        : null,
      namedRun,
    };
  }
}

/** The owner's read of the update of a machine's own doorway. The owner side starts none. */
export function updateOperations(updater: MachineUpdater): readonly Operation[] {
  return [
    {
      name: 'update',
      method: 'GET',
      turn: 'NONE',
      handle: () => Promise.resolve(updater.read()),
    },
  ];
}
