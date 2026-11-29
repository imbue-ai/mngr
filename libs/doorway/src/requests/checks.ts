import { posix } from 'node:path';

import { DoorwayError } from '../errors.js';
import type { RequestKind } from '../operations/types.js';
import {
  CustomServiceError,
  LOGIN_FLOWS,
  validateCredentialHeader,
  validateLoginFlow,
  type LoginFlow,
} from '../policy/customServices.js';
import {
  isJsonArray,
  isJsonObject,
  isStringArray,
  memberOf,
  type JsonObject,
  type JsonValue,
} from '../policy/json.js';
import { WILDCARD_PERMISSION_NAME, type ServiceScope } from '../policy/servicesCatalog.js';
import { isWorkspaceVerb } from './workspaceVerbs.js';

/**
 * Checking a permission request an agent files, kind by kind, as the
 * gateway's `permission_requests` extension checks one. The sentences are
 * that extension's, but for what is wrong inside a `login`, which is held to
 * the rules a registration is held to and refused in their sentence. A body
 * with half of a surrogate pair in it is refused here alone: the request
 * would be kept, and the list it is in could then not be read.
 *
 * A request for a feature of a computer is checked in full only on that
 * computer, which knows its own home directory. A machine checks its form,
 * and keeps it as it was written.
 */

export const REQUEST_KINDS: readonly RequestKind[] = [
  'predefined',
  'file-sharing',
  'workspace',
  'accounts',
  'custom-service',
  'remote-execution',
];

/** The kinds whose grant is for one of the user's computers or for the app, and is that computer's to write. */
const COMPUTER_REQUEST_KINDS: ReadonlySet<RequestKind> = new Set([
  'file-sharing',
  'remote-execution',
  'workspace',
  'accounts',
]);

const AGENT_ID_PATTERN = /^agent-[0-9a-fA-F]{32}$/;
const REQUEST_ID_PATTERN = /^[A-Za-z0-9._-]+$/;
// Half of a surrogate pair with no other half beside it, which JSON reads and writes as an escape.
const UNPAIRED_SURROGATE_PATTERN = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

const CUSTOM_SERVICE_SCHEMES = ['https', 'http'] as const;
const CUSTOM_SERVICE_DOMAIN_PATTERN = /^[a-z0-9-]+(?:\.[a-z0-9-]+)*$/;
const CUSTOM_SERVICE_MAX_DOMAIN_LENGTH = 253;
const GATEWAY_SELF_HOST = 'latchkey-self.invalid';
const MAX_CREDENTIAL_INSTRUCTIONS_LENGTH = 500;

const FILE_SHARING_ACCESS_MODES = ['READ', 'WRITE'] as const;
const FILE_SHARING_SYNC_CONFLICT_DEFAULT = 'NEWER';
const FILE_SHARING_SYNC_CONFLICTS: readonly string[] = [
  FILE_SHARING_SYNC_CONFLICT_DEFAULT,
  'THIS_COMPUTER',
  'WORKSPACE',
];
// Where a path that starts at the home directory is taken to start while only its form is checked.
const HOME_PLACEHOLDER = '/home';

const REMOTE_EXECUTION_PROGRAM_MAX_LENGTH = 512;
// A bare name, or a path that starts at `/` or `~/`, with no control character anywhere.
const REMOTE_EXECUTION_PROGRAM_PATTERN = /^(?:\/|~\/)?[^\x00-\x20\x7f/~-][^\x00-\x1f\x7f]*$/;

/** A request on the agent side is refused. The message is the sentence the agent is answered. */
export class AgentRequestError extends DoorwayError {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

function invalidBody(detail: string): AgentRequestError {
  return new AgentRequestError(400, `Invalid request body: ${detail}`);
}

/** Whether a value can name a request, and so the file one is kept in. */
export function isRequestId(value: string): boolean {
  return REQUEST_ID_PATTERN.test(value) && value !== '.' && value !== '..';
}

export function isComputerRequestKind(kind: RequestKind): boolean {
  return COMPUTER_REQUEST_KINDS.has(kind);
}

/** What a computer knows of itself that a request for one of its features is checked against. */
export interface ThisComputer {
  /** The computer's device id, or null where it was started without one. */
  readonly deviceId: string | null;
  readonly homeDirectory: string;
  readonly temporaryDirectory: string;
}

function quoted(names: readonly string[]): string {
  return names.map((name) => `'${name}'`).join(', ');
}

function holdsUnpairedSurrogate(value: JsonValue): boolean {
  if (typeof value === 'string') {
    return UNPAIRED_SURROGATE_PATTERN.test(value);
  }
  if (isJsonArray(value)) {
    return value.some(holdsUnpairedSurrogate);
  }
  if (isJsonObject(value)) {
    return Object.entries(value).some(
      ([name, member]) => UNPAIRED_SURROGATE_PATTERN.test(name) || holdsUnpairedSurrogate(member)
    );
  }
  return false;
}

function requireObject(value: JsonValue | undefined, message: string): JsonObject {
  if (!isJsonObject(value)) {
    throw invalidBody(message);
  }
  return value;
}

function requireNonEmptyString(parent: string, field: string, value: JsonValue | undefined): string {
  if (typeof value !== 'string' || value === '') {
    throw invalidBody(`${parent}'${field}' is required and must be a non-empty string.`);
  }
  return value;
}

function requireStringArray(parent: string, field: string, value: JsonValue | undefined): readonly string[] {
  if (!isStringArray(value)) {
    throw invalidBody(`${parent}'${field}' is required and must be an array of strings.`);
  }
  return value;
}

function refuseExtraneousFields(parent: string, allowed: readonly string[], object: JsonObject): void {
  const extraneous = Object.keys(object).filter((name) => !allowed.includes(name));
  if (extraneous.length > 0) {
    throw invalidBody(`unknown ${parent}field(s): ${quoted(extraneous)}.`);
  }
}

/** Whether a payload asks for a proxy. An absent field, null and false all ask for none. */
function readOptionalProxy(payload: JsonObject): boolean {
  const proxy = memberOf(payload, 'proxy');
  if (proxy === undefined || proxy === null) {
    return false;
  }
  if (typeof proxy !== 'boolean') {
    throw invalidBody("payload.'proxy' must be a boolean when present.");
  }
  return proxy;
}

function checkPredefinedPayload(payload: JsonValue, scopes: ReadonlyMap<string, ServiceScope>): JsonObject {
  const object = requireObject(payload, "'payload' must be a JSON object for type 'predefined'.");
  const scopeName = requireNonEmptyString('payload.', 'scope', memberOf(object, 'scope'));
  const permissions = requireStringArray('payload.', 'permissions', memberOf(object, 'permissions'));
  refuseExtraneousFields('payload ', ['scope', 'permissions', 'account', 'proxy'], object);
  const scope = scopes.get(scopeName);
  if (scope === undefined) {
    throw invalidBody(`payload.'scope' '${scopeName}' is not a known service scope in the catalog.`);
  }
  const valid = new Set([WILDCARD_PERMISSION_NAME, ...scope.permissions.map((permission) => permission.name)]);
  const unknown = permissions.filter((permission) => !valid.has(permission));
  if (unknown.length > 0) {
    throw invalidBody(
      `payload.'permissions' contains entries not valid for scope '${scopeName}': ${quoted(unknown)}.`
    );
  }
  const account = memberOf(object, 'account');
  if (account !== undefined && account !== null && typeof account !== 'string') {
    throw invalidBody("payload.'account' must be a string, null, or omitted.");
  }
  return {
    scope: scopeName,
    permissions: [...permissions],
    account: account ?? null,
    // Only an ask is kept: a request that asks for no proxy reads the same whether it said so or said nothing.
    ...(readOptionalProxy(object) ? { proxy: true } : {}),
  };
}

function checkCustomServiceDomain(rawDomain: JsonValue | undefined): string {
  if (typeof rawDomain !== 'string' || rawDomain === '') {
    throw invalidBody("payload.'domain' is required and must be a non-empty string.");
  }
  const domain = rawDomain.toLowerCase();
  if (domain.length > CUSTOM_SERVICE_MAX_DOMAIN_LENGTH) {
    throw invalidBody(
      `payload.'domain' is longer than ${String(CUSTOM_SERVICE_MAX_DOMAIN_LENGTH)} characters: ${rawDomain}.`
    );
  }
  if (!CUSTOM_SERVICE_DOMAIN_PATTERN.test(domain)) {
    throw invalidBody(
      "payload.'domain' is not a bare hostname: expected dot-separated labels of ASCII letters, digits and hyphens " +
        `(no scheme, port, path, underscore or wildcard; non-ASCII names in punycode): ${rawDomain}.`
    );
  }
  if (domain === GATEWAY_SELF_HOST) {
    throw invalidBody(`payload.'domain' is the latchkey gateway's own address: ${rawDomain}.`);
  }
  return domain;
}

function checkCustomServiceScheme(rawScheme: JsonValue | undefined): string {
  const scheme = typeof rawScheme === 'string' ? rawScheme.toLowerCase() : null;
  if (scheme === null || !CUSTOM_SERVICE_SCHEMES.some((candidate) => candidate === scheme)) {
    throw invalidBody(
      `payload.'scheme' is required and must be one of ${[...CUSTOM_SERVICE_SCHEMES].sort().join(', ')}. ` +
        `Got ${JSON.stringify(rawScheme)}.`
    );
  }
  return scheme;
}

// A registration takes a null for each of these as it takes none. A request
// is kept as it was filed, so one that holds such a null is refused, as the
// gateway's extension refuses it and in its sentence.
const NULL_FLOW_PARAM_REFUSALS: ReadonlyMap<string, string> = new Map([
  ['cookieUrl', "payload.login.'flow_params.cookieUrl' is required and must be a non-empty string."],
  ['header', "payload.login.'flow_params.header' is required and must be a non-empty string."],
  ['scopes', "payload.login.flow_params.'scopes' is required and must be an array of strings."],
  ['issuesRefreshTokens', "payload.login.'flow_params.issuesRefreshTokens' must be a boolean."],
]);

/**
 * The browser sign-in of a `custom-service` request, held to the rules a
 * registration of the service is held to, or null for a service with none.
 */
function checkCustomServiceLogin(login: JsonValue | undefined, domain: string, scheme: string): JsonObject | null {
  if (login === undefined || login === null) {
    return null;
  }
  const object = requireObject(login, "payload.'login' must be a JSON object, null, or omitted.");
  refuseExtraneousFields('payload.login ', ['url', 'flow', 'flow_params'], object);
  const flowName = memberOf(object, 'flow');
  const flow: LoginFlow | undefined = LOGIN_FLOWS.find((candidate) => candidate === flowName);
  if (flow === undefined) {
    throw invalidBody(
      `payload.login.'flow' is required and must be one of ${LOGIN_FLOWS.join(', ')}. Got ${JSON.stringify(flowName)}.`
    );
  }
  const url = requireNonEmptyString('payload.login.', 'url', memberOf(object, 'url'));
  const flowParams = memberOf(object, 'flow_params');
  if (!isJsonObject(flowParams)) {
    throw invalidBody(`payload.login.'flow_params' is required for the ${flow} login flow and must be a JSON object.`);
  }
  try {
    validateLoginFlow(domain, scheme, { url, flow, flowParams });
  } catch (error) {
    if (error instanceof CustomServiceError) {
      throw invalidBody(`payload.'login' cannot be used: ${error.message}`);
    }
    throw error;
  }
  for (const [name, refusal] of NULL_FLOW_PARAM_REFUSALS) {
    if (memberOf(flowParams, name) === null) {
      throw invalidBody(refusal);
    }
  }
  return { url, flow, flow_params: { ...flowParams } };
}

function checkCredentialInstructions(instructions: JsonValue): string {
  if (typeof instructions !== 'string' || instructions.trim() === '') {
    throw invalidBody("payload.'credential_instructions' must be a non-empty string.");
  }
  // Counted in code points, and not in the units a string is held in.
  if ([...instructions].length > MAX_CREDENTIAL_INSTRUCTIONS_LENGTH) {
    throw invalidBody(
      `payload.'credential_instructions' must be at most ${String(MAX_CREDENTIAL_INSTRUCTIONS_LENGTH)} characters.`
    );
  }
  return instructions;
}

function checkCustomServicePayload(payload: JsonValue): JsonObject {
  const object = requireObject(payload, "'payload' must be a JSON object for type 'custom-service'.");
  refuseExtraneousFields(
    'payload ',
    ['domain', 'scheme', 'login', 'header', 'credential_instructions', 'proxy'],
    object
  );
  const domain = checkCustomServiceDomain(memberOf(object, 'domain'));
  const scheme = checkCustomServiceScheme(memberOf(object, 'scheme'));
  const login = checkCustomServiceLogin(memberOf(object, 'login'), domain, scheme);
  const rawHeader = memberOf(object, 'header');
  let header: string | null = null;
  if (rawHeader !== undefined && rawHeader !== null) {
    if (login !== null) {
      throw invalidBody(
        "payload.'header' cannot be combined with 'login': a login flow supplies its own credential shape."
      );
    }
    if (typeof rawHeader !== 'string' || rawHeader === '') {
      throw invalidBody("payload.'header' is required and must be a non-empty string.");
    }
    try {
      header = validateCredentialHeader(rawHeader, "payload.'header'");
    } catch (error) {
      if (error instanceof CustomServiceError) {
        throw invalidBody(error.message);
      }
      throw error;
    }
  }
  const rawInstructions = memberOf(object, 'credential_instructions');
  let credentialInstructions: string | null = null;
  if (rawInstructions !== undefined && rawInstructions !== null) {
    if (login !== null) {
      throw invalidBody(
        "payload.'credential_instructions' cannot be combined with 'login': a sign-in has nothing to paste."
      );
    }
    credentialInstructions = checkCredentialInstructions(rawInstructions);
  }
  return {
    domain,
    scheme,
    login,
    header,
    credential_instructions: credentialInstructions,
    ...(readOptionalProxy(object) ? { proxy: true } : {}),
  };
}

function isWithinRoot(path: string, root: string): boolean {
  // Without regard to case, as the server that serves a shared path matches its roots.
  const loweredPath = path.toLowerCase();
  const loweredRoot = root.toLowerCase();
  return loweredPath === loweredRoot || loweredPath.startsWith(`${loweredRoot}/`);
}

function sharedRootsOf(computer: ThisComputer): readonly string[] {
  return [computer.homeDirectory, computer.temporaryDirectory]
    .filter((root) => root !== '')
    .map((root) => root.replace(/\/+$/, '') || '/');
}

/**
 * The path of a `file-sharing` request, absolute and with no step upwards.
 * On a computer a leading `~` becomes its home directory, and the path has
 * to lie under a directory the computer shares from. On a machine the path
 * is kept as written: the home directory is the computer's to know.
 */
function checkFileSharingPath(rawPath: JsonValue | undefined, computer: ThisComputer | null): string {
  if (typeof rawPath !== 'string' || rawPath === '') {
    throw invalidBody("payload.'path' is required and must be a non-empty string.");
  }
  const isHomeRelative = rawPath === '~' || rawPath.startsWith('~/');
  if (!isHomeRelative && rawPath.startsWith('~')) {
    throw invalidBody(
      "payload.'path' uses unsupported '~user' notation; only '~' or '~/...' " +
        `(the current user's home) is accepted. Got ${rawPath}.`
    );
  }
  // Spliced and not joined: a join would fold a `..` after the `~` away before it is looked for.
  const absolutePath = isHomeRelative ? `${computer?.homeDirectory ?? HOME_PLACEHOLDER}${rawPath.slice(1)}` : rawPath;
  if (!absolutePath.startsWith('/')) {
    throw invalidBody(`payload.'path' must be absolute (start with '/') or use '~' / '~/...': got ${rawPath}.`);
  }
  if (absolutePath.split(/[\\/]+/).includes('..')) {
    throw invalidBody(`payload.'path' contains a '..' segment, refusing as a path-traversal attempt: ${rawPath}.`);
  }
  const normalized = posix.normalize(absolutePath);
  if (!normalized.startsWith('/') || normalized.includes('/../') || normalized.endsWith('/..')) {
    throw invalidBody(`payload.'path' normalizes to a traversed path: ${rawPath} -> ${normalized}.`);
  }
  if (computer === null) {
    return rawPath;
  }
  const roots = sharedRootsOf(computer);
  if (!roots.some((root) => isWithinRoot(normalized, root))) {
    throw invalidBody(`payload.'path' must be within a shared root (${roots.join(', ')}); got ${rawPath}.`);
  }
  return absolutePath;
}

function checkFileSharingSync(sync: JsonValue): JsonObject {
  const object = requireObject(sync, "payload.'sync' must be a JSON object when present.");
  refuseExtraneousFields('payload.sync ', ['conflict'], object);
  const named = memberOf(object, 'conflict');
  const conflict = named === undefined ? FILE_SHARING_SYNC_CONFLICT_DEFAULT : named;
  if (typeof conflict !== 'string' || !FILE_SHARING_SYNC_CONFLICTS.includes(conflict)) {
    throw invalidBody(
      `payload.sync.'conflict' must be one of ${quoted(FILE_SHARING_SYNC_CONFLICTS)}; got '${String(conflict)}'.`
    );
  }
  return { conflict };
}

function checkFileSharingPayload(payload: JsonValue, computer: ThisComputer | null): JsonObject {
  const object = requireObject(payload, "'payload' must be a JSON object for type 'file-sharing'.");
  const path = checkFileSharingPath(memberOf(object, 'path'), computer);
  const access = requireNonEmptyString('payload.', 'access', memberOf(object, 'access'));
  if (!FILE_SHARING_ACCESS_MODES.some((mode) => mode === access)) {
    throw invalidBody(`payload.'access' must be one of ${quoted(FILE_SHARING_ACCESS_MODES)}; got '${access}'.`);
  }
  refuseExtraneousFields('payload ', ['path', 'access', 'sync'], object);
  const sync = memberOf(object, 'sync');
  return { path, access, ...(sync === undefined || sync === null ? {} : { sync: checkFileSharingSync(sync) }) };
}

function checkAccountsPayload(payload: JsonValue): JsonObject {
  const object = requireObject(payload, "'payload' must be a JSON object for type 'accounts'.");
  refuseExtraneousFields('payload ', [], object);
  return {};
}

function isRemoteExecutionProgram(program: JsonValue): program is string {
  return (
    typeof program === 'string' &&
    program !== '' &&
    program.length <= REMOTE_EXECUTION_PROGRAM_MAX_LENGTH &&
    program === program.trim() &&
    REMOTE_EXECUTION_PROGRAM_PATTERN.test(program) &&
    (!program.includes('/') || program.startsWith('/') || program.startsWith('~/'))
  );
}

function checkRemoteExecutionPayload(payload: JsonValue): JsonObject {
  const object = requireObject(payload, "'payload' must be a JSON object for type 'remote-execution'.");
  refuseExtraneousFields('payload ', ['program'], object);
  const program = memberOf(object, 'program');
  if (program === undefined || program === null) {
    return {};
  }
  if (!isRemoteExecutionProgram(program)) {
    throw invalidBody(
      "payload.'program' must be a bare program name or a path starting with '/' or '~/', " +
        `at most ${String(REMOTE_EXECUTION_PROGRAM_MAX_LENGTH)} characters, without surrounding whitespace ` +
        'or control characters.'
    );
  }
  return { program };
}

function checkWorkspacePayload(payload: JsonValue): JsonObject {
  const object = requireObject(payload, "'payload' must be a JSON object.");
  const permissions = requireStringArray('payload.', 'permissions', memberOf(object, 'permissions'));
  if (permissions.length === 0) {
    throw invalidBody("payload.'permissions' must list at least one verb.");
  }
  const unknown = permissions.filter((permission) => !isWorkspaceVerb(permission));
  if (unknown.length > 0) {
    throw invalidBody(`payload.'permissions' contains unknown minds-workspaces verb(s): ${quoted(unknown)}.`);
  }
  const target = memberOf(object, 'target_workspace_id');
  if (target !== undefined && target !== null) {
    if (typeof target !== 'string' || target === '') {
      throw invalidBody("payload.'target_workspace_id' must be a non-empty string, null, or omitted.");
    }
    if (!AGENT_ID_PATTERN.test(target)) {
      throw invalidBody(`payload.'target_workspace_id' must be a valid workspace (agent) id; got '${target}'.`);
    }
  }
  refuseExtraneousFields('payload ', ['permissions', 'target_workspace_id'], object);
  return { permissions: [...permissions], target_workspace_id: target ?? null };
}

export interface CheckedRequest {
  readonly agentId: string;
  readonly rationale: string;
  readonly kind: RequestKind;
  /** What the agent asked for, in the one form each kind is kept in. */
  readonly payload: JsonObject;
}

export interface RequestChecks {
  /** Every scope a `predefined` request may name, by name. */
  readonly scopes: ReadonlyMap<string, ServiceScope>;
  /** The computer the doorway runs on, or null on a machine, which checks a request for one by its form alone. */
  readonly computer: ThisComputer | null;
}

/**
 * Check the body of a request an agent files. Throws `AgentRequestError`
 * with the status and the sentence the agent is answered.
 */
export function checkRequestBody(body: JsonValue, checks: RequestChecks): CheckedRequest {
  if (!isJsonObject(body)) {
    throw invalidBody('expected a JSON object.');
  }
  if (holdsUnpairedSurrogate(body)) {
    throw invalidBody(
      'a string holds half of a surrogate pair (an escape such as \\ud83d with no second half), which is not text.'
    );
  }
  if (memberOf(body, 'request_id') !== undefined) {
    throw new AgentRequestError(
      400,
      "A permission request's request_id is assigned by the gateway; the body must not carry one."
    );
  }
  const agentId = requireNonEmptyString('', 'agent_id', memberOf(body, 'agent_id'));
  if (!AGENT_ID_PATTERN.test(agentId)) {
    throw invalidBody(
      `'agent_id' must be a valid agent id ('agent-' followed by 32 hex characters); got '${agentId}'.`
    );
  }
  const rationale = requireNonEmptyString('', 'rationale', memberOf(body, 'rationale'));
  const type = requireNonEmptyString('', 'type', memberOf(body, 'type'));
  const kind = REQUEST_KINDS.find((candidate) => candidate === type);
  if (kind === undefined) {
    throw invalidBody(`field 'type' must be one of ${quoted(REQUEST_KINDS)}; got '${type}'.`);
  }
  const rawPayload = memberOf(body, 'payload');
  if (rawPayload === undefined) {
    throw invalidBody("field 'payload' is required.");
  }
  refuseExtraneousFields('', ['agent_id', 'rationale', 'type', 'payload', 'target'], body);
  const payload = checkPayload(kind, rawPayload, checks);
  // A grant is written into the policy of whoever asks. Naming another is the app's to do, with its own credentials.
  if (memberOf(body, 'target') !== undefined) {
    throw new AgentRequestError(
      403,
      'only the desktop client may file a permission request against another permissions file.'
    );
  }
  return { agentId, rationale, kind, payload };
}

function checkPayload(kind: RequestKind, payload: JsonValue, checks: RequestChecks): JsonObject {
  switch (kind) {
    case 'predefined':
      return checkPredefinedPayload(payload, checks.scopes);
    case 'custom-service':
      return checkCustomServicePayload(payload);
    case 'file-sharing':
      return checkFileSharingPayload(payload, checks.computer);
    case 'remote-execution':
      return checkRemoteExecutionPayload(payload);
    case 'workspace':
      return checkWorkspacePayload(payload);
    case 'accounts':
      return checkAccountsPayload(payload);
  }
}
