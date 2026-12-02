import { execFile } from 'node:child_process';

import { DoorwayError } from '../errors.js';

/**
 * The one place the doorway's own source starts a process: `systemctl`, to
 * start the updater's unit. It is started with an argument list written here,
 * by a program at a path the doorway was configured with, and with no shell.
 * Nothing of a request reaches that list: what a run is to do is in a file
 * the unit reads (see operations/update.ts).
 */

const RUN_ARGUMENTS = ['start', '--no-block', 'imbue-doorway-update.service'] as const;

// `--no-block` has systemctl answer once the unit's start is queued, so this bounds a systemd that does not answer.
const QUEUE_TIMEOUT_MILLISECONDS = 10_000;
// What systemctl says of a unit it could not start is a line or two.
const OUTPUT_LIMIT_BYTES = 64 * 1024;
// systemctl needs nothing of the doorway's own environment, and is handed none of it.
const SYSTEMCTL_ENVIRONMENT = { PATH: '/usr/sbin:/usr/bin:/sbin:/bin' } as const;

/** The updater's unit could not be started. */
export class UpdaterUnitError extends DoorwayError {}

/** The updater's unit, as what starts an update sees it. */
export interface UpdaterUnit {
  /** Start the unit that installs an update, without waiting for the run. */
  start(): Promise<void>;
}

type SystemctlEnd =
  | { readonly kind: 'EXITED'; readonly exitCode: number; readonly said: string }
  | { readonly kind: 'TIMED_OUT' };

/** Run systemctl to start the unit. Rejects when the program could not be run at all. */
function runSystemctl(systemctlPath: string): Promise<SystemctlEnd> {
  return new Promise((resolve, reject) => {
    execFile(
      systemctlPath,
      [...RUN_ARGUMENTS],
      {
        timeout: QUEUE_TIMEOUT_MILLISECONDS,
        maxBuffer: OUTPUT_LIMIT_BYTES,
        env: SYSTEMCTL_ENVIRONMENT,
        shell: false,
        windowsHide: true,
      },
      (error, _standardOutput, standardError) => {
        if (error === null) {
          resolve({ kind: 'EXITED', exitCode: 0, said: standardError.trim() });
        } else if (typeof error.code === 'number') {
          resolve({ kind: 'EXITED', exitCode: error.code, said: standardError.trim() });
        } else if (error.killed === true && error.code !== 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER') {
          resolve({ kind: 'TIMED_OUT' });
        } else {
          reject(new UpdaterUnitError(`${systemctlPath} could not be run: ${error.message}`));
        }
      }
    );
  });
}

/** The updater's unit as systemd runs it, started with the `systemctl` at `systemctlPath`, which is absolute. */
export function createSystemctlUpdaterUnit(systemctlPath: string): UpdaterUnit {
  return {
    start: async () => {
      const end = await runSystemctl(systemctlPath);
      if (end.kind === 'TIMED_OUT') {
        throw new UpdaterUnitError('systemd did not take the start of the unit that updates the doorway.');
      }
      if (end.exitCode !== 0) {
        throw new UpdaterUnitError(
          `The unit that updates the doorway could not be started (${String(end.exitCode)}): ${end.said}`
        );
      }
    },
  };
}
