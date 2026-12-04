import { existsSync } from 'node:fs';

import { buildAccountGrant, listAccountGrants } from '../policy/accountScopes.js';
import { memberOf, type JsonObject } from '../policy/json.js';
import { computeConnectorPermissions, PermissionNotGrantableError } from '../policy/connectorPermissions.js';
import {
  readLimitedGrants,
  withLimitedGrant,
  withoutAccountLimitedGrants,
  writeLimitedGrants,
} from '../policy/limitedGrants.js';
import {
  readPolicy,
  readPolicyFormat,
  withoutRules,
  withRule,
  writePolicy,
  type PolicyDocument,
  type PolicyLocation,
} from '../policy/policyFile.js';
import {
  grantablePermissionNames,
  implicitPermissionNames,
  withImplicitPermissions,
  type ServiceScope,
} from '../policy/servicesCatalog.js';
import { requireBoolean, requireKnownMembers, requireNonEmptyText, requireText, requireTextList } from './body.js';
import type { BuiltCatalog } from './catalog.js';
import { readRoutes, requireRoute, routeThroughDesktopFirst, writeRoute } from './egressRoutes.js';
import { OperationRefusal } from './refusal.js';
import type { Operation, OperationCall } from './route.js';
import type { OperationRuntime } from './runtime.js';
import { readSnapshot } from './snapshot.js';
import type { SnapshotAnswer } from './types.js';

/**
 * Refuse a write to a policy that is not in the format this build writes: a
 * build that does not know a format cannot change a policy in it without
 * damaging it.
 */
export function requireCurrentPolicyFormat(policyLocation: PolicyLocation): void {
  const format = readPolicyFormat(policyLocation);
  if (format === 'OLD') {
    throw new OperationRefusal(
      'POLICY_FORMAT_OLD',
      "The machine's policy is in an older format, which has to be brought up to date before it is changed."
    );
  }
  if (format === 'NEWER') {
    throw new OperationRefusal(
      'POLICY_FORMAT_NEWER',
      "The machine's policy is in a format newer than this doorway writes."
    );
  }
}

function requireScope(catalog: BuiltCatalog, scopeName: string): ServiceScope {
  const scope = catalog.scopes.get(scopeName);
  if (scope === undefined) {
    throw new OperationRefusal('UNKNOWN_SERVICE', `No service of this machine has the scope ${scopeName}.`);
  }
  return scope;
}

/** The policy without every grant one account holds under the scopes given. */
function withoutAccountGrants(
  policy: PolicyDocument,
  scopeNames: ReadonlySet<string>,
  account: string
): PolicyDocument {
  const ruleKeys = listAccountGrants(policy)
    .filter((grant) => scopeNames.has(grant.scope) && grant.account === account)
    .map((grant) => grant.ruleKey);
  return withoutRules(policy, new Set(ruleKeys));
}

/**
 * Take from one account every grant it holds under the scopes given: the
 * ones the policy holds, and the ones that hold for a number of requests.
 */
export function removeAccountGrants(
  policyLocation: PolicyLocation,
  scopeNames: ReadonlySet<string>,
  account: string
): void {
  writePolicy(policyLocation, withoutAccountGrants(readPolicy(policyLocation), scopeNames, account));
  const limited = readLimitedGrants(policyLocation);
  const kept = withoutAccountLimitedGrants(limited, scopeNames, account);
  if (kept.length !== limited.length) {
    writeLimitedGrants(policyLocation, kept);
  }
}

/**
 * The policy without one permission of what one account holds under one
 * scope, read from the rules by their structure. A rule left with no
 * permission is removed.
 */
function withoutPermission(
  policy: PolicyDocument,
  scopeName: string,
  account: string,
  permission: string
): PolicyDocument {
  let updated = policy;
  for (const held of listAccountGrants(policy)) {
    if (held.scope !== scopeName || held.account !== account || !held.permissions.includes(permission)) {
      continue;
    }
    const kept = held.permissions.filter((name) => name !== permission);
    updated = kept.length === 0 ? withoutRules(updated, new Set([held.ruleKey])) : withRule(updated, held.ruleKey, kept, {});
  }
  return updated;
}

/** The policy a grant is written into: the one the file holds, or the one a host starts from where it has no file yet. */
function readPolicyToGrantInto(runtime: OperationRuntime, policyLocation: PolicyLocation): PolicyDocument {
  return existsSync(policyLocation.permissionsPath) ? readPolicy(policyLocation) : runtime.host.seedPolicy();
}

function withGrant(
  policy: PolicyDocument,
  scope: ServiceScope,
  account: string,
  permissions: readonly string[]
): PolicyDocument {
  const grant = buildAccountGrant(scope.scope, account, permissions, scope.scopeSchema);
  return withRule(policy, grant.ruleKey, grant.permissions, grant.schemas);
}

/** What makes a grant one that holds for a number of requests, and no part of the policy. */
export interface GrantLimit {
  /** The permission request the grant answers. */
  readonly requestId: string;
  readonly useLimit: number;
  readonly grantedAt: Date;
}

/**
 * Set what one account may do within one scope, from the body `policy/grant`
 * takes, and with it put a desktop first on the route of the scope's service
 * when the body names one. Everything is checked before anything is written,
 * and the policy is written last.
 *
 * With a `limit`, the policy's rules stay as they are and the grant is kept
 * beside the policy, for the number of requests the limit names. A host
 * with no policy file is then given the one it starts from: the gateway
 * holds a caller to a file, and answers no request of one that has none.
 */
export async function carryOutGrant(
  runtime: OperationRuntime,
  policyLocation: PolicyLocation,
  body: JsonObject,
  limit: GrantLimit | null = null
): Promise<void> {
  requireKnownMembers(body, ['scope', 'account', 'permissions', 'proxy_device_id']);
  const scopeName = requireNonEmptyText(body, 'scope');
  const account = requireText(body, 'account');
  const permissions = requireTextList(body, 'permissions');
  const proxyDeviceId =
    memberOf(body, 'proxy_device_id') === undefined ? null : requireNonEmptyText(body, 'proxy_device_id');
  if (permissions.length === 0) {
    throw new OperationRefusal(
      'BAD_REQUEST',
      'A grant names at least one permission. Revoking is an operation of its own.'
    );
  }
  const catalog = await runtime.catalog.current();
  const scope = requireScope(catalog, scopeName);
  const grantable = grantablePermissionNames(scope);
  const notGrantable = permissions.filter((permission) => !grantable.includes(permission));
  if (notGrantable.length > 0) {
    throw new OperationRefusal(
      'BAD_REQUEST',
      `These permissions cannot be granted under the scope ${scope.scope}: ${notGrantable.join(', ')}.`
    );
  }
  requireCurrentPolicyFormat(policyLocation);
  const isAccountStored = (await runtime.store.listAccounts()).some(
    (stored) => stored.service === scope.serviceName && stored.account === account
  );
  if (!isAccountStored) {
    throw new OperationRefusal('ACCOUNT_NOT_STORED', 'No credential is stored for that account.');
  }
  const policy = readPolicyToGrantInto(runtime, policyLocation);
  const limitedGrants =
    limit === null
      ? null
      : withLimitedGrant(readLimitedGrants(policyLocation), {
          request_id: limit.requestId,
          scope: scope.scope,
          account,
          permissions: [...permissions],
          implicit_permissions: [...implicitPermissionNames(scope)],
          schemas: buildAccountGrant(scope.scope, account, permissions, scope.scopeSchema).schemas,
          remaining_uses: limit.useLimit,
          granted_at: limit.grantedAt.toISOString(),
        });
  if (proxyDeviceId !== null) {
    const routeByServiceName = readRoutes(policyLocation, policy, catalog);
    writeRoute(
      policyLocation,
      routeByServiceName,
      scope.serviceName,
      routeThroughDesktopFirst(routeByServiceName, scope.serviceName, proxyDeviceId)
    );
  }
  if (limitedGrants === null) {
    writePolicy(policyLocation, withGrant(policy, scope, account, withImplicitPermissions(scope, permissions)));
    return;
  }
  writePolicy(policyLocation, policy);
  writeLimitedGrants(policyLocation, limitedGrants);
}

async function grant(runtime: OperationRuntime, call: OperationCall): Promise<SnapshotAnswer> {
  await carryOutGrant(runtime, call.policy, call.body);
  return { snapshot: await readSnapshot(runtime, call.policy) };
}

/**
 * Set where one service's requests leave from. The rules file is all that
 * is written: a computer a route names sends the service's requests out
 * only where it agreed to, which is that computer's own to keep.
 */
async function route(runtime: OperationRuntime, call: OperationCall): Promise<SnapshotAnswer> {
  requireKnownMembers(call.body, ['service', 'route']);
  const serviceName = requireNonEmptyText(call.body, 'service');
  const hops = requireTextList(call.body, 'route');
  // The answer holds the snapshot, so a doorway that could not read one refuses before it changes anything.
  runtime.store.environment();
  const catalog = await runtime.catalog.current();
  if (!catalog.services.has(serviceName)) {
    throw new OperationRefusal('UNKNOWN_SERVICE', `This machine has no service named ${serviceName}.`);
  }
  writeRoute(
    call.policy,
    readRoutes(call.policy, readPolicy(call.policy), catalog),
    serviceName,
    requireRoute(hops)
  );
  return { snapshot: await readSnapshot(runtime, call.policy) };
}

async function toggle(runtime: OperationRuntime, call: OperationCall): Promise<SnapshotAnswer> {
  requireKnownMembers(call.body, ['scope', 'account', 'permission', 'is_enabled']);
  const scopeName = requireNonEmptyText(call.body, 'scope');
  const account = requireText(call.body, 'account');
  const permission = requireNonEmptyText(call.body, 'permission');
  const isEnabled = requireBoolean(call.body, 'is_enabled');
  // The answer holds the snapshot, so a doorway that could not read one refuses before it changes anything.
  runtime.store.environment();
  const catalog = await runtime.catalog.current();
  // A permission is turned off whatever the catalog lists: a grant under the
  // scope of a service the machine no longer has (a plugin set aside, a
  // registration removed) is one a snapshot shows, and so one a client can
  // take away.
  if (!isEnabled && !catalog.scopes.has(scopeName)) {
    requireCurrentPolicyFormat(call.policy);
    writePolicy(call.policy, withoutPermission(readPolicy(call.policy), scopeName, account, permission));
    return { snapshot: await readSnapshot(runtime, call.policy) };
  }
  const scope = requireScope(catalog, scopeName);
  requireCurrentPolicyFormat(call.policy);

  // The set is worked out from what the policy holds now, and not from what
  // the client last saw, so two clients that turn two permissions do not
  // undo each other.
  const policy = readPolicyToGrantInto(runtime, call.policy);
  const held = listAccountGrants(policy).filter(
    (heldGrant) => heldGrant.scope === scope.scope && heldGrant.account === account
  );
  const current = [...new Set(held.flatMap((heldGrant) => heldGrant.permissions))];
  let updated: readonly string[];
  try {
    updated = computeConnectorPermissions(scope, current, permission, isEnabled);
  } catch (error) {
    if (error instanceof PermissionNotGrantableError) {
      throw new OperationRefusal('BAD_REQUEST', error.message);
    }
    throw error;
  }
  const isUnchanged = updated.length === current.length && updated.every((name, index) => name === current[index]);
  if (!isUnchanged) {
    writePolicy(
      call.policy,
      updated.length === 0
        ? withoutRules(policy, new Set(held.map((heldGrant) => heldGrant.ruleKey)))
        : withGrant(policy, scope, account, updated)
    );
  }
  return { snapshot: await readSnapshot(runtime, call.policy) };
}

async function revoke(runtime: OperationRuntime, call: OperationCall): Promise<SnapshotAnswer> {
  requireKnownMembers(call.body, ['service', 'account']);
  const serviceName = requireNonEmptyText(call.body, 'service');
  const account = requireText(call.body, 'account');
  // The answer holds the snapshot, so a doorway that could not read one refuses before it changes anything.
  runtime.store.environment();
  const service = (await runtime.catalog.current()).services.get(serviceName);
  requireCurrentPolicyFormat(call.policy);
  // A service the catalog does not list (a plugin set aside, a registration
  // removed) may still have grants, which a snapshot shows. They are under
  // the one scope such a service has, which is named after it.
  const scopeNames = new Set(service === undefined ? [serviceName] : service.entry.scopes.map((scope) => scope.scope));
  removeAccountGrants(call.policy, scopeNames, account);
  return { snapshot: await readSnapshot(runtime, call.policy) };
}

export function policyOperations(runtime: OperationRuntime): readonly Operation[] {
  return [
    { name: 'policy.grant', method: 'POST', turn: 'WHOLE', handle: (call) => grant(runtime, call) },
    { name: 'policy.toggle', method: 'POST', turn: 'WHOLE', handle: (call) => toggle(runtime, call) },
    { name: 'policy.revoke', method: 'POST', turn: 'WHOLE', handle: (call) => revoke(runtime, call) },
    { name: 'policy.route', method: 'POST', turn: 'WHOLE', handle: (call) => route(runtime, call) },
  ];
}
