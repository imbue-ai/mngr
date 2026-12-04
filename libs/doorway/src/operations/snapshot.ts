import { describeError } from '../errors.js';
import { listAccountGrants } from '../policy/accountScopes.js';
import { DesktopEgressError } from '../policy/desktopEgress.js';
import { readGrantsBeforeSplit } from '../policy/grantsSplit.js';
import { compareText } from '../policy/json.js';
import { readLimitedGrants } from '../policy/limitedGrants.js';
import { listOwnPermissions } from '../policy/ownPermissions.js';
import {
  listRules,
  PolicyFileError,
  readPolicy,
  readPolicyFormat,
  type PolicyDocument,
  type PolicyLocation,
} from '../policy/policyFile.js';
import type { BuiltCatalog } from './catalog.js';
import { readRoutes } from './egressRoutes.js';
import type { Operation } from './route.js';
import type { OperationRuntime } from './runtime.js';
import type { MachineSnapshot, PolicyFragment, SnapshotLimitedGrant, SnapshotRoute } from './types.js';

/**
 * Each service's route, for every service that has one other than the
 * machine alone. A rules file that cannot be read as one answers no route,
 * and says so in the log: a guess at a route would answer one the machine's
 * router does not follow.
 */
function listRoutes(
  runtime: OperationRuntime,
  policyLocation: PolicyLocation,
  policy: PolicyDocument,
  catalog: BuiltCatalog
): readonly SnapshotRoute[] {
  let routeByServiceName: ReadonlyMap<string, readonly string[]>;
  try {
    routeByServiceName = readRoutes(policyLocation, policy, catalog);
  } catch (error) {
    if (error instanceof DesktopEgressError) {
      runtime.host.logger.warning(`Answering no route, because the rules file cannot be used: ${describeError(error)}`);
      return [];
    }
    throw error;
  }
  return [...routeByServiceName]
    .map(([service, route]) => ({ service, route }))
    .sort((left, right) => compareText(left.service, right.service));
}

/**
 * The grants that hold for a number of requests. A file of them that cannot
 * be read answers none, and says so in the log: the gateway lets nothing
 * through by such a file, so none is what holds.
 */
function listLimitedGrants(runtime: OperationRuntime, policyLocation: PolicyLocation): readonly SnapshotLimitedGrant[] {
  try {
    return readLimitedGrants(policyLocation).map((grant) => ({
      scope: grant.scope,
      account: grant.account,
      permissions: grant.permissions,
      remaining_uses: grant.remaining_uses,
    }));
  } catch (error) {
    if (error instanceof PolicyFileError) {
      runtime.host.logger.warning(`Answering no grant for a number of requests: ${describeError(error)}`);
      return [];
    }
    throw error;
  }
}

/**
 * What a machine's policy held for the user's computers before those grants
 * became each computer's own, or null where the policy's location keeps no
 * such file.
 */
function readGrantsBeforeSplitAnswer(policyLocation: PolicyLocation): PolicyFragment | null {
  const fragment =
    policyLocation.grantsBeforeSplitPath === null ? null : readGrantsBeforeSplit(policyLocation.grantsBeforeSplitPath);
  if (fragment === null) {
    return null;
  }
  return {
    rules: listRules({ rules: fragment.rules }).map((rule) => ({ [rule.key]: rule.permissions })),
    schemas: fragment.schemas,
  };
}

/** What the machine holds under one policy, as a client needs it. It holds no credential. */
export async function readSnapshot(
  runtime: OperationRuntime,
  policyLocation: PolicyLocation
): Promise<MachineSnapshot> {
  const catalog = await runtime.catalog.current();
  const accounts = await runtime.store.listAccounts();
  const policy = readPolicy(policyLocation);
  return {
    catalog_version: catalog.answer.version,
    is_store_shared: runtime.host.isStoreShared,
    policy_format: readPolicyFormat(policyLocation),
    accounts,
    grants: listAccountGrants(policy).map((grant) => ({
      scope: grant.scope,
      account: grant.account,
      permissions: grant.permissions,
    })),
    limited_grants: listLimitedGrants(runtime, policyLocation),
    own_permissions: listOwnPermissions(policy).map((permission) => ({
      name: permission.name,
      is_granted: permission.isGranted,
      is_defined: permission.isDefined,
    })),
    routes: listRoutes(runtime, policyLocation, policy, catalog),
    grants_before_split: readGrantsBeforeSplitAnswer(policyLocation),
  };
}

export function snapshotOperations(runtime: OperationRuntime): readonly Operation[] {
  return [
    {
      name: 'snapshot',
      method: 'GET',
      turn: 'NONE',
      handle: (call) => readSnapshot(runtime, call.policy),
    },
  ];
}
