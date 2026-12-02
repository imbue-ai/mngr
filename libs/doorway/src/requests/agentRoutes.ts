import { existsSync, readFileSync } from 'node:fs';
import type * as http from 'node:http';

import type { Extension, ExtensionContext } from 'latchkey';

import { describeError } from '../errors.js';
import { BodyTooLargeError, readBody } from '../http.js';
import type { CatalogServiceRecord } from '../operations/catalog.js';
import {
  hasMachineOfItsOwn,
  hostOfPolicyPath,
  hostPolicyLocation,
  isSamePolicyFile,
} from '../operations/policyLocation.js';
import { OperationRefusal } from '../operations/refusal.js';
import type { OperationRuntime } from '../operations/runtime.js';
import {
  MACHINE_UPDATE_PATH,
  OPERATION_BODY_LIMIT_BYTES,
  OPERATION_ERROR_STATUS,
  REQUESTS_CHANGED_PATH,
} from '../operations/types.js';
import type { MachineUpdater } from '../operations/update.js';
import { isJsonObject, parseJson, type JsonValue } from '../policy/json.js';
import { WILDCARD_PERMISSION_NAME } from '../policy/servicesCatalog.js';
import type { RequestChangeFeed } from './changes.js';
import { AgentRequestError, isRequestId } from './checks.js';
import { keepRequest, scopesToCheck, type Filing } from './filing.js';

/**
 * The routes of the agent side that a doorway answers itself, ahead of the
 * gateway's extension files: filing a permission request and withdrawing
 * one, and on a machine what an agent reads of its own policy and of what a
 * service offers, and the update of the machine's own doorway. Each is an
 * extension of the gateway, so a request reaches it only once the gateway
 * held it to its password and to the caller's policy.
 */

const REQUESTS_PATH = '/permission-requests';
const PERMISSIONS_PATH = '/permissions';
const SELF_PERMISSIONS_PATH = '/permissions/self';
const AVAILABLE_PERMISSIONS_PATH_PREFIX = '/permissions/available/';
const DEVICE_HEADER = 'x-latchkey-device';
const EVERY_DEVICE = '*';
const SERVICE_NAME_PATTERN = /^[a-z0-9][a-z0-9_-]*$/;
const WILDCARD_PERMISSION_DESCRIPTION =
  'Unrestricted access: every request permitted under this scope. Use only ' +
  'when no narrower permission covers what you need.';
// A request names a path alone, which is read against this.
const REQUEST_URL_BASE = 'http://placeholder.invalid';

function sendAgentJson(response: http.ServerResponse, status: number, body: unknown): void {
  const text = `${JSON.stringify(body, null, 2)}\n`;
  response.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(text),
  });
  response.end(text);
}

function sendNothing(response: http.ServerResponse): void {
  response.writeHead(204);
  response.end();
}

function isAt(pathname: string, path: string): boolean {
  return pathname === path || pathname === `${path}/`;
}

function isUnder(pathname: string, prefix: string): boolean {
  return pathname === prefix || pathname.startsWith(`${prefix}/`);
}

/** The one segment a path holds after a prefix, decoded, or null when it holds none or more than one. */
function segmentAfter(pathname: string, prefix: string): string | null {
  if (!pathname.startsWith(prefix)) {
    return null;
  }
  const segment = pathname.slice(prefix.length);
  if (segment === '' || segment.includes('/')) {
    return null;
  }
  try {
    return decodeURIComponent(segment);
  } catch (error) {
    if (error instanceof URIError) {
      return segment;
    }
    throw error;
  }
}

function deviceHeaderOf(request: http.IncomingMessage): string {
  const raw = request.headers[DEVICE_HEADER];
  return (Array.isArray(raw) ? raw.join(',') : (raw ?? '')).trim();
}

/**
 * The computers a request names in its device header: every one when it
 * names none, which is what a request filed with no computer in mind means.
 */
function readAddressedDevices(request: http.IncomingMessage): '*' | readonly string[] {
  const value = deviceHeaderOf(request);
  if (value === '' || value === EVERY_DEVICE) {
    return EVERY_DEVICE;
  }
  const deviceIds = [
    ...new Set(
      value
        .split(',')
        .map((part) => part.trim())
        .filter((part) => part !== '')
    ),
  ];
  if (deviceIds.length === 0 || deviceIds.includes(EVERY_DEVICE)) {
    throw new AgentRequestError(
      400,
      "The X-Latchkey-Device header must name one desktop, a comma-separated list of desktops, or '*' for all of them."
    );
  }
  return deviceIds;
}

async function readJsonBody(request: http.IncomingMessage): Promise<JsonValue> {
  let text: string;
  try {
    text = (await readBody(request, OPERATION_BODY_LIMIT_BYTES)).toString('utf-8');
  } catch (error) {
    if (error instanceof BodyTooLargeError) {
      throw new AgentRequestError(413, error.message);
    }
    throw error;
  }
  if (text.trim() === '') {
    throw new AgentRequestError(400, 'Invalid request body: expected a JSON object, got empty body.');
  }
  try {
    return parseJson(text);
  } catch (error) {
    if (error instanceof SyntaxError) {
      throw new AgentRequestError(400, `Invalid request body: not valid JSON: ${error.message}`);
    }
    throw error;
  }
}

/** Keep a request an agent files under the policy it is for, and answer the record that was kept. */
async function answerFiling(
  runtime: OperationRuntime,
  request: http.IncomingMessage,
  response: http.ServerResponse,
  policyPath: string,
  devices: Filing['devices']
): Promise<void> {
  const body = await readJsonBody(request);
  const record = await runtime.writes.run(async () =>
    keepRequest(runtime, body, await scopesToCheck(runtime, body), {
      requestId: runtime.requests.newRequestId(),
      policyPath,
      devices,
      createdAt: new Date().toISOString(),
    })
  );
  runtime.host.announceRequestsChanged(record.target);
  sendAgentJson(response, 201, record);
}

/** Withdraw a pending request of the caller's own policy: it is removed, and no verdict is recorded. */
async function answerWithdrawal(
  runtime: OperationRuntime,
  response: http.ServerResponse,
  requestId: string,
  policyPath: string
): Promise<void> {
  if (!isRequestId(requestId)) {
    throw new AgentRequestError(
      400,
      'Invalid request_id: must match /^[A-Za-z0-9._-]+$/ to be safe to use as a filename.'
    );
  }
  await runtime.writes.run(() => {
    const record = runtime.requests.readPending(requestId);
    if (
      record === null ||
      !isSamePolicyFile(record.target, policyPath) ||
      runtime.requests.readVerdict(requestId) !== null
    ) {
      throw new AgentRequestError(404, `Permission request '${requestId}' not found.`);
    }
    runtime.requests.removePending(requestId);
    return Promise.resolve();
  });
  runtime.host.announceRequestsChanged(policyPath);
  sendNothing(response);
}

/** The policy the gateway holds the caller to, as its file holds it. */
function answerOwnPolicy(response: http.ServerResponse, context: ExtensionContext): void {
  const path = context.permissionsConfigPath;
  if (!existsSync(path)) {
    throw new AgentRequestError(404, `permissions.json not found at ${path}`);
  }
  let policy: JsonValue;
  try {
    policy = parseJson(readFileSync(path, 'utf-8'));
  } catch (error) {
    if (error instanceof SyntaxError) {
      throw new AgentRequestError(500, `permissions.json at ${path} is malformed: not valid JSON: ${error.message}`);
    }
    throw error;
  }
  if (!isJsonObject(policy)) {
    throw new AgentRequestError(500, `permissions.json at ${path} is malformed: top-level value is not an object`);
  }
  sendAgentJson(response, 200, policy);
}

function describeAvailableScopes(service: CatalogServiceRecord): readonly unknown[] {
  return service.entry.scopes.map((scope) => ({
    scope: scope.scope,
    display_name: scope.displayName,
    ...(scope.displayName === service.entry.displayName ? {} : { service_display_name: service.entry.displayName }),
    ...(scope.description === null ? {} : { description: scope.description }),
    permissions: [
      // Every scope admits the permission that covers it whole, so it is offered first under each.
      { name: WILDCARD_PERMISSION_NAME, description: WILDCARD_PERMISSION_DESCRIPTION },
      ...scope.permissions.map((permission) => ({
        name: permission.name,
        ...(permission.description === null ? {} : { description: permission.description }),
        ...(permission.isImplicit ? { is_implicit: true } : {}),
      })),
    ],
  }));
}

/** What one service of the machine's catalog offers: each of its scopes, and the permissions under each. */
async function answerAvailablePermissions(
  runtime: OperationRuntime,
  response: http.ServerResponse,
  serviceName: string
): Promise<void> {
  if (!SERVICE_NAME_PATTERN.test(serviceName)) {
    throw new AgentRequestError(400, `Invalid service name '${serviceName}': must match /^[a-z0-9][a-z0-9_-]*$/.`);
  }
  const service = (await runtime.catalog.current()).services.get(serviceName);
  if (service === undefined) {
    throw new AgentRequestError(404, `No permission catalog entry for service '${serviceName}'.`);
  }
  sendAgentJson(response, 200, describeAvailableScopes(service));
}

/**
 * The update of the machine's own doorway: a read of how it stands, and the
 * start of one, each answered with how the update then stands. Any agent may
 * ask: the machine installs only a release its repository's signed index
 * lists, and only one newer than the one it runs.
 */
async function answerUpdate(
  updater: MachineUpdater,
  request: http.IncomingMessage,
  response: http.ServerResponse,
  pathname: string
): Promise<void> {
  const method = (request.method ?? 'GET').toUpperCase();
  if (method === 'GET') {
    sendAgentJson(response, 200, updater.read());
  } else if (method === 'POST') {
    sendAgentJson(response, 200, await updater.start(await readJsonBody(request)));
  } else {
    throw new AgentRequestError(404, `This machine serves nothing at ${method} ${pathname}.`);
  }
}

function pathnameOf(request: http.IncomingMessage): string {
  return new URL(request.url ?? '', REQUEST_URL_BASE).pathname;
}

/**
 * Answer a refusal as the gateway's extension files answer one: a status and
 * one sentence. Anything else that went wrong is the doorway's own failure,
 * which is logged and answered without what it was.
 */
function sendFailure(runtime: OperationRuntime, response: http.ServerResponse, route: string, error: unknown): void {
  if (response.headersSent) {
    response.destroy();
    return;
  }
  if (error instanceof AgentRequestError) {
    sendAgentJson(response, error.status, { error: error.message });
  } else if (error instanceof OperationRefusal) {
    sendAgentJson(response, OPERATION_ERROR_STATUS[error.code], { error: error.message });
  } else {
    runtime.host.logger.error(`The agent route ${route} failed: ${describeError(error)}`);
    sendAgentJson(response, 500, { error: 'Internal error: the doorway failed to answer the request.' });
  }
}

/**
 * The agent routes of a machine's doorway. Everything under the two
 * prefixes is answered here, with a 404 for what is no route, because a
 * machine keeps its own requests and its own policy. The one request left
 * for the extension that forwards to a computer is a read of the caller's
 * policy that names a computer: the grants for a computer's own features are
 * in the policy that computer keeps, so only it can answer what it shares.
 * The update of the machine's doorway is answered here too.
 */
export function createMachineAgentExtension(runtime: OperationRuntime, policyPath: string): Extension {
  const handle = async (
    request: http.IncomingMessage,
    response: http.ServerResponse,
    context: ExtensionContext,
    pathname: string
  ): Promise<void> => {
    const method = (request.method ?? 'GET').toUpperCase();
    const requestId = segmentAfter(pathname, `${REQUESTS_PATH}/`);
    const serviceName = segmentAfter(pathname, AVAILABLE_PERMISSIONS_PATH_PREFIX);
    if (method === 'POST' && isAt(pathname, REQUESTS_PATH)) {
      await answerFiling(runtime, request, response, policyPath, readAddressedDevices(request));
    } else if (method === 'DELETE' && requestId !== null) {
      await answerWithdrawal(runtime, response, requestId, policyPath);
    } else if (method === 'GET' && isAt(pathname, SELF_PERMISSIONS_PATH)) {
      answerOwnPolicy(response, context);
    } else if (method === 'GET' && serviceName !== null) {
      await answerAvailablePermissions(runtime, response, serviceName);
    } else {
      throw new AgentRequestError(404, `This machine serves nothing at ${method} ${pathname}.`);
    }
  };
  return {
    name: 'machine_requests',
    handler: async (request, response, context) => {
      const pathname = pathnameOf(request);
      const updater = pathname === MACHINE_UPDATE_PATH ? runtime.updater : null;
      if (updater === null && !isUnder(pathname, REQUESTS_PATH) && !isUnder(pathname, PERMISSIONS_PATH)) {
        return false;
      }
      const method = (request.method ?? 'GET').toUpperCase();
      if (method === 'GET' && isAt(pathname, SELF_PERMISSIONS_PATH) && deviceHeaderOf(request) !== '') {
        return false;
      }
      try {
        if (updater === null) {
          await handle(request, response, context, pathname);
        } else {
          await answerUpdate(updater, request, response, pathname);
        }
      } catch (error) {
        sendFailure(runtime, response, pathname, error);
      }
      return true;
    },
  };
}

/**
 * The agent routes of the doorway of the user's computer. A request is
 * answered here when the policy its caller is held to is that of a workspace
 * on this computer, and when a machine says its own requests changed. One a
 * machine with no doorway forwards, and one the app itself sends, is left as
 * it is for the gateway's extension file.
 *
 * CLEANUP: the two no longer have to be told apart once the extension file
 * goes, in phase 14 of specs/web-desktop-consolidation.
 */
export function createDesktopAgentExtension(
  runtime: OperationRuntime,
  hostsDirectory: string,
  feed: RequestChangeFeed
): Extension {
  return {
    name: 'local_requests',
    handler: async (request, response, context) => {
      const pathname = pathnameOf(request);
      if (!isUnder(pathname, REQUESTS_PATH)) {
        return false;
      }
      const method = (request.method ?? 'GET').toUpperCase();
      const hostId = hostOfPolicyPath(hostsDirectory, context.permissionsConfigPath);
      if (hostId === null) {
        return false;
      }
      if (method === 'POST' && isAt(pathname, REQUESTS_CHANGED_PATH)) {
        feed.publish(hostId);
        sendNothing(response);
        return true;
      }
      const requestId = segmentAfter(pathname, `${REQUESTS_PATH}/`);
      const isFiling = method === 'POST' && isAt(pathname, REQUESTS_PATH);
      const isWithdrawal = method === 'DELETE' && requestId !== null;
      if ((!isFiling && !isWithdrawal) || hasMachineOfItsOwn(hostsDirectory, hostId)) {
        return false;
      }
      const policyPath = hostPolicyLocation(hostsDirectory, hostId).permissionsPath;
      try {
        if (isFiling) {
          await answerFiling(runtime, request, response, policyPath, null);
        } else {
          await answerWithdrawal(runtime, response, requestId ?? '', policyPath);
        }
      } catch (error) {
        sendFailure(runtime, response, pathname, error);
      }
      return true;
    },
  };
}
