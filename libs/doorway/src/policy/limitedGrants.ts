import { existsSync, readFileSync } from 'node:fs';

import { createSchemaRegistry, type DecomposedRequest, type SchemaRegistry } from '@imbue-ai/detent';

import { removeFileIfPresent, writeFileAtomically } from '../machine/files.js';
import { accountScopeKey } from './accountScopes.js';
import { isJsonArray, isJsonObject, isStringArray, memberOf, parseJson, type JsonObject, type JsonValue } from './json.js';
import { PolicyFileError, type PolicyLocation } from './policyFile.js';

/**
 * Grants that hold for a number of requests. A policy's own file holds what
 * an account may do for as long as the grant stands, and the gateway reads
 * that file alone. A grant with a limit is kept beside it, in a file of its
 * own, and is looked at only for a request the policy refused: each such
 * request it lets through is one of its uses, and a grant with none left is
 * removed.
 *
 * A scope's implicit permissions are the handshake a client makes before it
 * can ask for anything, so a request they cover is let through for as long
 * as the grant has a use left, and is none of its uses, whether or not a
 * chosen permission covers it too.
 */

export const LIMITED_GRANT_USE_LIMIT_MAX = 1000;

/** One grant with a limit, as its file holds it. */
export interface LimitedGrant {
  /** The permission request the grant was the answer to, which is what tells one grant from another. */
  readonly request_id: string;
  readonly scope: string;
  readonly account: string;
  /** The permissions that were chosen: a request one of them covers, and no implicit permission does, is one of the grant's uses. */
  readonly permissions: readonly string[];
  readonly implicit_permissions: readonly string[];
  /** The definitions the grant needs beside the policy's own: of the account's rule, and of a scope the permission library does not define. */
  readonly schemas: JsonObject;
  readonly remaining_uses: number;
  /** When it was granted, as an ISO 8601 time in UTC. */
  readonly granted_at: string;
}

/** How a request stands to one grant: outside it, part of its handshake, or one of its uses. */
export type LimitedGrantMatch = 'NONE' | 'HANDSHAKE' | 'USE';

function isUseCount(value: JsonValue | undefined): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0;
}

function readGrant(value: JsonValue, path: string): LimitedGrant {
  const entry = isJsonObject(value) ? value : {};
  const requestId = memberOf(entry, 'request_id');
  const scope = memberOf(entry, 'scope');
  const account = memberOf(entry, 'account');
  const permissions = memberOf(entry, 'permissions');
  const implicitPermissions = memberOf(entry, 'implicit_permissions');
  const schemas = memberOf(entry, 'schemas');
  const remainingUses = memberOf(entry, 'remaining_uses');
  const grantedAt = memberOf(entry, 'granted_at');
  if (
    typeof requestId !== 'string' ||
    typeof scope !== 'string' ||
    typeof account !== 'string' ||
    !isStringArray(permissions) ||
    !isStringArray(implicitPermissions) ||
    !isJsonObject(schemas) ||
    !isUseCount(remainingUses) ||
    typeof grantedAt !== 'string'
  ) {
    throw new PolicyFileError(`The file at ${path} holds an entry that is no grant.`);
  }
  return {
    request_id: requestId,
    scope,
    account,
    permissions,
    implicit_permissions: implicitPermissions,
    schemas,
    remaining_uses: remainingUses,
    granted_at: grantedAt,
  };
}

/** The grants with a limit kept beside a policy, in the order they were granted, or none where there is no file. */
export function readLimitedGrants(location: PolicyLocation): readonly LimitedGrant[] {
  const path = location.limitedGrantsPath;
  if (!existsSync(path)) {
    return [];
  }
  let parsed: JsonValue;
  try {
    parsed = parseJson(readFileSync(path, 'utf-8'));
  } catch (error) {
    if (error instanceof SyntaxError) {
      throw new PolicyFileError(`The file at ${path} is not JSON.`);
    }
    throw error;
  }
  const grants = isJsonObject(parsed) ? memberOf(parsed, 'grants') : undefined;
  if (!isJsonArray(grants)) {
    throw new PolicyFileError(`The file at ${path} holds no list of grants.`);
  }
  return grants.map((grant) => readGrant(grant, path));
}

/** Keep these grants beside a policy and no other. With none to keep, the file goes. */
export function writeLimitedGrants(location: PolicyLocation, grants: readonly LimitedGrant[]): void {
  if (grants.length === 0) {
    removeFileIfPresent(location.limitedGrantsPath);
    return;
  }
  writeFileAtomically(location.limitedGrantsPath, `${JSON.stringify({ grants }, null, 2)}\n`);
}

/** The grants with `grant` among them, in the place of the one the same request was answered with before. */
export function withLimitedGrant(grants: readonly LimitedGrant[], grant: LimitedGrant): readonly LimitedGrant[] {
  const isHeld = grants.some((held) => held.request_id === grant.request_id);
  return isHeld ? grants.map((held) => (held.request_id === grant.request_id ? grant : held)) : [...grants, grant];
}

/** The grants without every one an account holds under the scopes given. */
export function withoutAccountLimitedGrants(
  grants: readonly LimitedGrant[],
  scopeNames: ReadonlySet<string>,
  account: string
): readonly LimitedGrant[] {
  return grants.filter((grant) => !(scopeNames.has(grant.scope) && grant.account === account));
}

/** The grants with one use taken of the one the request `requestId` was answered with, and without it once it has none left. */
export function withUseTaken(grants: readonly LimitedGrant[], requestId: string): readonly LimitedGrant[] {
  return grants
    .map((grant) => (grant.request_id === requestId ? { ...grant, remaining_uses: grant.remaining_uses - 1 } : grant))
    .filter((grant) => grant.remaining_uses > 0);
}

function definitionsOf(schemas: JsonObject): Record<string, Record<string, unknown>> {
  const definitions: Record<string, Record<string, unknown>> = {};
  for (const [name, definition] of Object.entries(schemas)) {
    if (isJsonObject(definition)) {
      definitions[name] = { ...definition };
    }
  }
  return definitions;
}

function isCovered(registry: SchemaRegistry, schemaNames: readonly string[], request: DecomposedRequest): boolean {
  return schemaNames.some((name) => registry.get(name)?.match(request) === true);
}

/**
 * How a request stands to one grant, read as the permission library reads a
 * rule of the policy: the request has to be within the scope for the
 * account, and covered by one of the permissions. `policySchemas` are the
 * definitions of the policy the grant is kept beside, which is where the
 * permissions of a service the library does not ship are defined.
 */
export function matchLimitedGrant(
  grant: LimitedGrant,
  policySchemas: JsonObject,
  request: DecomposedRequest,
  isWithoutBuiltinSchemas: boolean
): LimitedGrantMatch {
  const registry = createSchemaRegistry(
    { schemas: { ...definitionsOf(policySchemas), ...definitionsOf(grant.schemas) }, rules: [] },
    isWithoutBuiltinSchemas
  );
  if (!isCovered(registry, [accountScopeKey(grant.scope, grant.account)], request)) {
    return 'NONE';
  }
  if (isCovered(registry, grant.implicit_permissions, request)) {
    return 'HANDSHAKE';
  }
  return isCovered(registry, grant.permissions, request) ? 'USE' : 'NONE';
}
