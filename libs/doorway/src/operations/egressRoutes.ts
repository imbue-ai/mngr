import { existsSync, mkdirSync, readFileSync } from 'node:fs';
import { dirname } from 'node:path';

import { writeFileAtomically } from '../machine/files.js';
import {
  describeInvalidHops,
  listDesktopEgressGrants,
  parseDesktopEgressRules,
  resolveDesktopEgressRoutes,
  routeWithDesktopFirst,
  SELF_HOP,
  serializeDesktopEgressRules,
  type DesktopEgressRoute,
} from '../policy/desktopEgress.js';
import { readGrantsBeforeSplit } from '../policy/grantsSplit.js';
import type { PolicyDocument, PolicyLocation } from '../policy/policyFile.js';
import type { BuiltCatalog } from './catalog.js';
import { OperationRefusal } from './refusal.js';

/** Reading and writing the routes of a policy's rules file, which says where each service's requests leave from. */

/**
 * The route of every service the rules file sends anywhere but the machine
 * alone. Throws `DesktopEgressError` for a rules file that cannot be used.
 */
export function readRoutes(
  policyLocation: PolicyLocation,
  policy: PolicyDocument,
  catalog: BuiltCatalog
): ReadonlyMap<string, DesktopEgressRoute> {
  if (!existsSync(policyLocation.rulesPath)) {
    return new Map();
  }
  // CLEANUP: the grants are read only for a rules file from before routes (see `legacyEnabledServiceNames`).
  // On a machine they left the policy for the file beside it, which is read for them too.
  const beforeSplit =
    policyLocation.grantsBeforeSplitPath === null ? null : readGrantsBeforeSplit(policyLocation.grantsBeforeSplitPath);
  const grants = [
    ...listDesktopEgressGrants(policy),
    ...(beforeSplit === null
      ? []
      : listDesktopEgressGrants({ rules: beforeSplit.rules, schemas: beforeSplit.schemas })),
  ];
  return resolveDesktopEgressRoutes(
    parseDesktopEgressRules(readFileSync(policyLocation.rulesPath, 'utf-8')),
    grants,
    (serviceName) => catalog.services.get(serviceName)?.entry.scopes.map((scope) => scope.scope) ?? []
  );
}

export function requireRoute(hops: readonly string[]): DesktopEgressRoute {
  const problem = describeInvalidHops(hops);
  if (problem !== null) {
    throw new OperationRefusal('INVALID_ROUTE', `That is no route: ${problem}.`);
  }
  return hops;
}

/** The route a service has with one desktop put first on it, refused when the desktop's id is not one. */
export function routeThroughDesktopFirst(
  routeByServiceName: ReadonlyMap<string, DesktopEgressRoute>,
  serviceName: string,
  deviceId: string
): DesktopEgressRoute {
  if (deviceId === SELF_HOP) {
    throw new OperationRefusal('INVALID_ROUTE', 'The machine itself is no computer to put first on a route.');
  }
  return requireRoute(routeWithDesktopFirst(routeByServiceName.get(serviceName) ?? [SELF_HOP], deviceId));
}

/**
 * Write the rules file that gives one service a route and leaves every
 * other's as it is. Every route is written as a route, so a file from before
 * routes stops being one. A file that already says the same is left alone.
 */
export function writeRoute(
  policyLocation: PolicyLocation,
  routeByServiceName: ReadonlyMap<string, DesktopEgressRoute>,
  serviceName: string,
  route: DesktopEgressRoute
): void {
  const text = serializeDesktopEgressRules(new Map([...routeByServiceName, [serviceName, route]]));
  const isFilePresent = existsSync(policyLocation.rulesPath);
  if (isFilePresent ? readFileSync(policyLocation.rulesPath, 'utf-8') === text : text === '{}\n') {
    return;
  }
  mkdirSync(dirname(policyLocation.rulesPath), { recursive: true });
  writeFileAtomically(policyLocation.rulesPath, text);
}
