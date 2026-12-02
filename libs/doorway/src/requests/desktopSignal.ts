import { existsSync, readdirSync, readFileSync } from 'node:fs';
import * as http from 'node:http';
import { join } from 'node:path';

import { describeError } from '../errors.js';
import { GATEWAY_PASSWORD_HEADER, GATEWAY_PERMISSIONS_OVERRIDE_HEADER } from '../gateway.js';
import type { Logger } from '../logging.js';
import { DEVICE_RECORD_SUFFIX } from '../machine/files.js';
import { REQUESTS_CHANGED_PATH } from '../operations/types.js';
import { isJsonObject, memberOf, parseJson, type JsonValue } from '../policy/json.js';

/**
 * Telling the user's desktops that a machine's requests changed. Each
 * desktop that announced itself holds a tunnel to its own gateway open on
 * this machine, and handed over the password and the token that gateway
 * takes from this machine. A desktop that hears it reads the machine's
 * requests again, so nothing of the change is sent.
 */

// Where a desktop's tunnel binds on the machine.
const LOOPBACK_HOST = '127.0.0.1';
const SIGNAL_DEADLINE_MILLISECONDS = 5_000;
const HIGHEST_PORT = 65_535;

interface AnnouncedDesktop {
  readonly deviceId: string;
  readonly port: number;
  readonly gatewayPassword: string;
  readonly permissionsOverride: string;
}

function textMember(record: JsonValue, key: string): string | null {
  const value = isJsonObject(record) ? memberOf(record, key) : undefined;
  return typeof value === 'string' && value !== '' ? value : null;
}

function readAnnouncedDesktop(directory: string, fileName: string): AnnouncedDesktop | null {
  let record: JsonValue;
  try {
    record = parseJson(readFileSync(join(directory, fileName), 'utf-8'));
  } catch (error) {
    // A record that is gone since the directory was listed, or that is no JSON, is no desktop to tell.
    if (error instanceof SyntaxError || (error instanceof Error && 'code' in error && error.code === 'ENOENT')) {
      return null;
    }
    throw error;
  }
  const deviceId = fileName.slice(0, -DEVICE_RECORD_SUFFIX.length);
  const port = isJsonObject(record) ? memberOf(record, 'port') : undefined;
  const gatewayPassword = textMember(record, 'gateway_password');
  const permissionsOverride = textMember(record, 'permissions_override');
  if (
    textMember(record, 'device_id') !== deviceId ||
    typeof port !== 'number' ||
    !Number.isInteger(port) ||
    port <= 0 ||
    port > HIGHEST_PORT ||
    gatewayPassword === null ||
    permissionsOverride === null
  ) {
    return null;
  }
  return { deviceId, port, gatewayPassword, permissionsOverride };
}

export class DesktopSignal {
  private readonly devicesDirectory: string;
  private readonly logger: Logger;
  private readonly deadlineMilliseconds: number;
  private readonly inFlight = new Set<http.ClientRequest>();
  private isStopped = false;

  /** `deadlineMilliseconds` is how long a desktop is given to answer before its signal is ended. */
  constructor(devicesDirectory: string, logger: Logger, deadlineMilliseconds: number = SIGNAL_DEADLINE_MILLISECONDS) {
    this.devicesDirectory = devicesDirectory;
    this.logger = logger;
    this.deadlineMilliseconds = deadlineMilliseconds;
  }

  /**
   * Tell every desktop that announced itself that this machine's requests
   * changed. Nothing waits for the answers, and a desktop that gives none
   * fails nothing: it reads the requests when it next connects. The change
   * is made by the time this is called, so a record that cannot be read or
   * sent to is logged and fails nothing either.
   */
  tellDesktops(): void {
    if (this.isStopped) {
      return;
    }
    let fileNames: readonly string[];
    try {
      fileNames = existsSync(this.devicesDirectory) ? readdirSync(this.devicesDirectory) : [];
    } catch (error) {
      this.logger.warning(`The desktops were not told that requests changed: ${describeError(error)}`);
      return;
    }
    for (const fileName of fileNames) {
      if (!fileName.endsWith(DEVICE_RECORD_SUFFIX)) {
        continue;
      }
      try {
        const desktop = readAnnouncedDesktop(this.devicesDirectory, fileName);
        if (desktop !== null) {
          this.tell(desktop);
        }
      } catch (error) {
        this.logger.warning(
          `The desktop of ${fileName} was not told that requests changed: ${describeError(error)}`
        );
      }
    }
  }

  /** End the signals that are still waiting for an answer. */
  stop(): void {
    this.isStopped = true;
    for (const request of [...this.inFlight]) {
      request.destroy();
    }
  }

  private tell(desktop: AnnouncedDesktop): void {
    const request = http.request({
      host: LOOPBACK_HOST,
      port: desktop.port,
      method: 'POST',
      path: REQUESTS_CHANGED_PATH,
      headers: {
        [GATEWAY_PASSWORD_HEADER]: desktop.gatewayPassword,
        [GATEWAY_PERMISSIONS_OVERRIDE_HEADER]: desktop.permissionsOverride,
        'Content-Length': 0,
      },
    });
    this.inFlight.add(request);
    const deadline = setTimeout(() => {
      request.destroy(new Error(`no answer within ${String(this.deadlineMilliseconds)} milliseconds`));
    }, this.deadlineMilliseconds);
    request.once('close', () => {
      clearTimeout(deadline);
      this.inFlight.delete(request);
    });
    request.once('response', (response) => {
      response.resume();
      if (response.statusCode === undefined || response.statusCode >= 300) {
        this.logger.warning(
          `The desktop ${desktop.deviceId} answered ${String(response.statusCode)} when told that requests changed.`
        );
      }
    });
    request.once('error', (error) => {
      if (!this.isStopped) {
        this.logger.info(
          `The desktop ${desktop.deviceId} was not told that requests changed: ${describeError(error)}`
        );
      }
    });
    request.end();
  }
}
