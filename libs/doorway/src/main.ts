#!/usr/bin/env node
import { parseRole, readDesktopConfiguration, readMachineConfiguration } from './configuration.js';
import { startDesktopDoorway } from './desktopRole.js';
import { describeError } from './errors.js';
import { createStreamLogger, type Logger } from './logging.js';
import { startMachineDoorway } from './machineRole.js';
import type { RunningDoorway } from './running.js';

const PARENT_WATCH_INTERVAL_MILLISECONDS = 2_000;

function isProcessAlive(processId: number): boolean {
  try {
    process.kill(processId, 0);
    return true;
  } catch (error) {
    // EPERM means the process exists and is not ours to signal.
    return typeof error === 'object' && error !== null && 'code' in error && error.code === 'EPERM';
  }
}

async function startDoorway(logger: Logger): Promise<{ running: RunningDoorway; parentProcessId: number | null }> {
  const role = parseRole(process.argv[2]);
  if (role === 'desktop') {
    const configuration = readDesktopConfiguration(process.env);
    return {
      running: await startDesktopDoorway(configuration, logger),
      parentProcessId: configuration.parentProcessId,
    };
  }
  return { running: await startMachineDoorway(readMachineConfiguration(process.env), logger), parentProcessId: null };
}

async function main(): Promise<void> {
  // A process that holds decrypted credentials must not open Node.js's
  // inspector for whoever sends it SIGUSR1, which a handler of any kind
  // prevents.
  process.on('SIGUSR1', () => undefined);
  const logger = createStreamLogger(process.stderr);
  const { running, parentProcessId } = await startDoorway(logger);

  let isShuttingDown = false;
  const shutDown = (reason: string): void => {
    if (isShuttingDown) {
      // A second signal means the caller will not wait for the first.
      process.exit(1);
    }
    isShuttingDown = true;
    logger.info(`Stopping: ${reason}`);
    running.stop().then(
      () => process.exit(0),
      (error: unknown) => {
        logger.error(`Failed to stop cleanly: ${describeError(error)}`);
        process.exit(1);
      }
    );
  };
  process.on('SIGINT', () => {
    shutDown('received SIGINT');
  });
  process.on('SIGTERM', () => {
    shutDown('received SIGTERM');
  });

  if (parentProcessId !== null) {
    // The process that started this doorway holds its port and its socket for
    // it. Once it is gone, nothing would stop this one or start another at them.
    setInterval(() => {
      if (!isShuttingDown && !isProcessAlive(parentProcessId)) {
        shutDown(`the process ${String(parentProcessId)} that started this doorway is gone`);
      }
    }, PARENT_WATCH_INTERVAL_MILLISECONDS).unref();
  }
}

main().catch((error: unknown) => {
  process.stderr.write(`The doorway failed to start: ${describeError(error)}\n`);
  process.exit(1);
});
