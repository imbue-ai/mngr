import { existsSync } from 'node:fs';

import { decomposeRequest } from '@imbue-ai/detent';

import { describeError } from '../errors.js';
import type { RefusedRequest, RefusedRequestCheck } from '../gateway.js';
import type { Logger } from '../logging.js';
import type { OperationRuntime } from '../operations/runtime.js';
import { matchLimitedGrant, readLimitedGrants, withUseTaken, writeLimitedGrants } from '../policy/limitedGrants.js';
import { readPolicy, schemasOf, type PolicyLocation } from '../policy/policyFile.js';

/**
 * The second look a doorway's gateway takes at a request the caller's policy
 * refused: whether a grant that holds for a number of requests, kept beside
 * that policy, lets it through.
 */

async function takeUse(logger: Logger, location: PolicyLocation, refused: RefusedRequest): Promise<boolean> {
  const grants = readLimitedGrants(location);
  const held = grants.filter((grant) => grant.account === refused.account && grant.remaining_uses > 0);
  if (held.length === 0) {
    return false;
  }
  const request = await decomposeRequest(refused.request, { account: refused.account });
  const policySchemas = schemasOf(readPolicy(location));
  const matches = held.map((grant) => ({
    grant,
    match: matchLimitedGrant(grant, policySchemas, request, refused.isWithoutBuiltinSchemas),
  }));
  if (matches.some(({ match }) => match === 'HANDSHAKE')) {
    return true;
  }
  const used = matches.find(({ match }) => match === 'USE')?.grant;
  if (used === undefined) {
    return false;
  }
  writeLimitedGrants(location, withUseTaken(grants, used.request_id));
  logger.info(
    `A request under the scope ${used.scope} took a use of the grant the request ${used.request_id} was answered ` +
      `with, which has ${String(used.remaining_uses - 1)} left.`
  );
  return true;
}

/**
 * `locatePolicy` answers the policy a caller was held to, by the path of its
 * file, or null for a file that is no policy this doorway keeps grants
 * beside. A use is taken in a turn among the doorway's writes, so two
 * requests cannot both take a grant's last one, and no grant is written
 * over while one is counted. A failure lets nothing through: the request
 * stays refused, as the policy left it.
 */
export function createLimitedGrantCheck(
  runtime: OperationRuntime,
  locatePolicy: (policyPath: string) => PolicyLocation | null
): RefusedRequestCheck {
  const logger = runtime.host.logger;
  return async (refused) => {
    try {
      const location = locatePolicy(refused.policyPath);
      if (location === null || !existsSync(location.limitedGrantsPath)) {
        return false;
      }
      return await runtime.writes.run(() => takeUse(logger, location, refused));
    } catch (error) {
      logger.error(
        `A request the policy at ${refused.policyPath} refused could not be held to the grants beside it: ` +
          describeError(error)
      );
      return false;
    }
  };
}
