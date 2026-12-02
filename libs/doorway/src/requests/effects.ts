import { accountScopeKey, buildAccountScopeSchema } from '../policy/accountScopes.js';
import { GATEWAY_SELF_SCOPE } from '../policy/baseline.js';
import { memberOf, type JsonObject, type JsonValue } from '../policy/json.js';
import { AgentRequestError, type CheckedRequest, type ThisComputer } from './checks.js';
import { loadWorkspaceVerbs, type WorkspaceVerb } from './workspaceVerbs.js';

/**
 * What approving a request as it was filed writes into a policy: the rules
 * and the schemas they name, as the gateway's `permission_requests`
 * extension works them out, which is the code that still writes them for a
 * request for a feature of the computer it runs on.
 *
 * Every grant for a computer's feature or for the Studio API is a permission
 * of the rule for the gateway's own routes, so a policy holds one such rule
 * and the order of its rules decides nothing.
 */

const STUDIO_API_PATH_PREFIX = '/minds-api-proxy/api/v1';
const FILE_SHARING_PATH_PREFIX = `${STUDIO_API_PATH_PREFIX}/files`;
const ACCOUNTS_PATH_PREFIX = `${STUDIO_API_PATH_PREFIX}/accounts`;
const REMOTE_EXECUTION_PATH_PREFIX = `${STUDIO_API_PATH_PREFIX}/remote-execution`;
const ACCOUNTS_PERMISSION_NAME = 'minds-accounts-read';
const ANY_WORKSPACE_SEGMENT = '[^/]+';

const FILE_SHARING_READ_METHODS = ['GET', 'HEAD', 'OPTIONS', 'PROPFIND'] as const;
// Without COPY and MOVE: each names a second path in a header, which a grant for one path does not hold.
const FILE_SHARING_WRITE_ONLY_METHODS = ['PUT', 'DELETE', 'PROPPATCH', 'MKCOL', 'LOCK', 'UNLOCK'] as const;

function escapeForPattern(literal: string): string {
  return literal.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/** A path as a request's address holds it once parsed, which is what a grant's pattern is matched against. */
function asRequestPath(path: string): string {
  const url = new URL('http://placeholder.invalid');
  url.pathname = path;
  return url.pathname;
}

function selfGrant(schemas: JsonObject, permissionNames: readonly string[]): JsonObject {
  return { schemas, rules: [{ [GATEWAY_SELF_SCOPE]: [...permissionNames] }] };
}

function predefinedEffect(payload: JsonObject): JsonObject {
  const scope = memberOf(payload, 'scope');
  const account = memberOf(payload, 'account');
  const permissions = memberOf(payload, 'permissions');
  // A request that names no account grants nothing as filed: whoever approves it names the account.
  if (typeof scope !== 'string' || typeof account !== 'string' || permissions === undefined) {
    return {};
  }
  const ruleKey = accountScopeKey(scope, account);
  return {
    schemas: { [ruleKey]: buildAccountScopeSchema(scope, account) },
    rules: [{ [ruleKey]: permissions }],
  };
}

function fileSharingEffect(deviceId: string, path: string, access: string): JsonObject {
  const permissionName = `minds-file-server-${access.toLowerCase()}-${deviceId}:${path}`;
  const sharedPath = asRequestPath(`${FILE_SHARING_PATH_PREFIX}/${deviceId}${path}`);
  return selfGrant(
    {
      [permissionName]: {
        properties: {
          method: {
            enum:
              access === 'READ'
                ? [...FILE_SHARING_READ_METHODS]
                : [...FILE_SHARING_READ_METHODS, ...FILE_SHARING_WRITE_ONLY_METHODS],
          },
          // The path itself and everything under it, and no sibling whose name only starts the same.
          path: { type: 'string', pattern: `^${escapeForPattern(sharedPath)}(/.*)?$` },
        },
        required: ['method', 'path'],
      },
    },
    [permissionName]
  );
}

function accountsEffect(): JsonObject {
  return selfGrant(
    {
      [ACCOUNTS_PERMISSION_NAME]: {
        properties: {
          method: { const: 'GET' },
          path: { type: 'string', pattern: `^${ACCOUNTS_PATH_PREFIX}(/|$)` },
        },
        required: ['method', 'path'],
      },
    },
    [ACCOUNTS_PERMISSION_NAME]
  );
}

function remoteExecutionEffect(deviceId: string, program: string | null): JsonObject {
  const permissionName =
    program === null ? `remote-execution-${deviceId}` : `remote-execution-${deviceId}:${program}`;
  // The path is held to this one desktop's route exactly, so the grant cannot widen to another's.
  const properties: Record<string, JsonValue> = {
    method: { const: 'POST' },
    path: { const: `${REMOTE_EXECUTION_PATH_PREFIX}/${deviceId}` },
  };
  const required = ['method', 'path'];
  if (program !== null) {
    // The program is in the address and not the body, which the gateway does not read for a check.
    properties['queryParams'] = {
      type: 'object',
      properties: { program: { const: program } },
      required: ['program'],
    };
    required.push('queryParams');
  }
  return selfGrant({ [permissionName]: { properties, required } }, [permissionName]);
}

function workspaceVerbSchema(verb: WorkspaceVerb, path: JsonObject): JsonObject {
  const method: JsonObject = typeof verb.method === 'string' ? { const: verb.method } : { enum: [...verb.method] };
  return { properties: { method, path }, required: ['method', 'path'] };
}

function workspaceEffect(permissions: readonly string[], targetWorkspaceId: string | null): JsonObject {
  const { pathPrefix, verbByName } = loadWorkspaceVerbs();
  const schemas: Record<string, JsonValue> = {};
  const grantedNames: string[] = [];
  for (const name of permissions) {
    const verb = verbByName.get(name);
    if (verb === undefined) {
      continue;
    }
    if (verb.kind !== 'targeted') {
      schemas[name] = workspaceVerbSchema(
        verb,
        verb.kind === 'collection' ? { const: pathPrefix } : { type: 'string', pattern: `^${pathPrefix}(/|$)` }
      );
      grantedNames.push(name);
      continue;
    }
    // A verb for one workspace is a schema of its own, so a later grant for another adds to it and replaces nothing.
    const grantedName = targetWorkspaceId === null ? name : `${name}-${targetWorkspaceId}`;
    const idSegment = targetWorkspaceId === null ? ANY_WORKSPACE_SEGMENT : escapeForPattern(targetWorkspaceId);
    schemas[grantedName] = workspaceVerbSchema(verb, {
      type: 'string',
      pattern: `^${pathPrefix}/${idSegment}${verb.suffix ?? ''}`,
    });
    grantedNames.push(grantedName);
  }
  return selfGrant(schemas, grantedNames);
}

function requireDeviceId(computer: ThisComputer): string {
  if (computer.deviceId === null) {
    throw new AgentRequestError(
      503,
      'File sharing is not configured on this gateway: LATCHKEY_EXTENSION_LOCAL_DEVICE_ID is not set.'
    );
  }
  return computer.deviceId;
}

function textMember(payload: JsonObject, key: string): string | null {
  const value = memberOf(payload, key);
  return typeof value === 'string' ? value : null;
}

/**
 * What approving a checked request as it was filed writes. A machine works
 * none out for a request for a computer's feature, which is that computer's
 * to work out, and nobody does for a `custom-service` request: the account
 * its grant is for does not exist until the service was signed in to.
 */
export function effectOf(request: CheckedRequest, computer: ThisComputer | null): JsonObject {
  const { payload } = request;
  switch (request.kind) {
    case 'predefined':
      return predefinedEffect(payload);
    case 'custom-service':
      return {};
    case 'file-sharing':
      return computer === null
        ? {}
        : fileSharingEffect(
            requireDeviceId(computer),
            textMember(payload, 'path') ?? '',
            textMember(payload, 'access') ?? ''
          );
    case 'remote-execution':
      return computer === null ? {} : remoteExecutionEffect(requireDeviceId(computer), textMember(payload, 'program'));
    case 'accounts':
      return computer === null ? {} : accountsEffect();
    case 'workspace': {
      const permissions = memberOf(payload, 'permissions');
      return computer === null
        ? {}
        : workspaceEffect(
            Array.isArray(permissions) ? permissions.filter((name) => typeof name === 'string') : [],
            textMember(payload, 'target_workspace_id')
          );
    }
  }
}
