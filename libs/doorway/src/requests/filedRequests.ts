import { existsSync, readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

import { describeError } from '../errors.js';
import { LatchkeyCommandError } from '../gateway.js';
import {
  FILED_REQUEST_FILE_SUFFIX,
  filedRequestsDirectoryOf,
  removeFileIfPresent,
} from '../machine/files.js';
import { OperationRefusal } from '../operations/refusal.js';
import type { OperationRuntime } from '../operations/runtime.js';
import { isJsonObject, isStringArray, memberOf, parseJson, type JsonObject, type JsonValue } from '../policy/json.js';
import { AgentRequestError, isRequestId } from './checks.js';
import { keepRequest, scopesToCheck } from './filing.js';

/**
 * Turning the copies a machine kept of the requests it forwarded into the
 * requests it keeps itself.
 *
 * Before a machine kept its own requests, it forwarded each to the user's
 * desktops and kept the agent's body, unchecked, for the desktops that were
 * not connected. Each such copy is checked as a request is when it is filed,
 * and kept as pending under the id it always had.
 *
 * CLEANUP: this module goes in phase 14 of specs/web-desktop-consolidation,
 * once no machine holds such a copy.
 */

const EVERY_DEVICE = '*';

function readCopy(path: string): JsonObject | null {
  let parsed: JsonValue;
  try {
    parsed = parseJson(readFileSync(path, 'utf-8'));
  } catch (error) {
    if (error instanceof SyntaxError) {
      return null;
    }
    throw error;
  }
  return isJsonObject(parsed) ? parsed : null;
}

/**
 * Keep every copy that passes the check as a pending request under the
 * policy at `policyPath`, and drop the ones that do not. A copy is removed
 * once its request is kept, so stopping anywhere leaves the rest to be
 * turned at the next start, and none is turned twice.
 *
 * A copy that names a scope is checked against the catalog, which a machine
 * whose credential store cannot be opened has none of. Such a copy stays
 * where it is, for a later start to turn.
 */
export async function adoptFiledRequests(runtime: OperationRuntime, policyPath: string): Promise<void> {
  const directory = filedRequestsDirectoryOf(runtime.host.latchkeyDirectory);
  if (!existsSync(directory)) {
    return;
  }
  const { logger } = runtime.host;
  for (const fileName of readdirSync(directory).sort()) {
    if (!fileName.endsWith(FILED_REQUEST_FILE_SUFFIX)) {
      continue;
    }
    const path = join(directory, fileName);
    const copy = readCopy(path);
    const requestId = copy === null ? undefined : memberOf(copy, 'request_id');
    const body = copy === null ? undefined : memberOf(copy, 'body');
    if (copy === null || typeof requestId !== 'string' || !isRequestId(requestId) || body === undefined) {
      logger.warning(`Dropped ${fileName}, which is no copy of a filed permission request.`);
      removeFileIfPresent(path);
      continue;
    }
    if (runtime.requests.readPending(requestId) === null && runtime.requests.readVerdict(requestId) === null) {
      const createdAt = memberOf(copy, 'created_at');
      const devices = memberOf(copy, 'devices');
      try {
        keepRequest(runtime, body, await scopesToCheck(runtime, body), {
          requestId,
          policyPath,
          devices: isStringArray(devices) ? devices : EVERY_DEVICE,
          createdAt: typeof createdAt === 'string' ? createdAt : new Date().toISOString(),
        });
      } catch (error) {
        if (error instanceof OperationRefusal || error instanceof LatchkeyCommandError) {
          logger.warning(
            `Left the filed permission request ${requestId} as the copy it is, to be tried when the doorway ` +
              `next starts: it could not be checked (${describeError(error)})`
          );
          continue;
        }
        if (!(error instanceof AgentRequestError)) {
          throw error;
        }
        // Why it does not pass says what the agent asked for, which is not for a log.
        logger.warning(
          `Dropped the filed permission request ${requestId}: it does not pass the check a request is filed with.`
        );
      }
    }
    removeFileIfPresent(path);
  }
}
