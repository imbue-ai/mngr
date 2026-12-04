import { existsSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, join } from 'node:path';

import { decomposeRequest } from '@imbue-ai/detent';
import { beforeEach, describe, expect, it } from 'vitest';

import { MACHINE_ENCRYPTION_KEY_FILENAME } from '../src/machine/files.js';
import { hostPolicyLocation, machinePolicyLocation } from '../src/operations/policyLocation.js';
import type { StoredRequestRecord } from '../src/operations/types.js';
import { accountScopeKey, buildAccountScopeSchema } from '../src/policy/accountScopes.js';
import type { JsonObject } from '../src/policy/json.js';
import {
  matchLimitedGrant,
  readLimitedGrants,
  withLimitedGrant,
  withUseTaken,
  writeLimitedGrants,
  type LimitedGrant,
} from '../src/policy/limitedGrants.js';
import { PolicyFileError, type PolicyLocation } from '../src/policy/policyFile.js';
import {
  addDesktopHost,
  createRecordingLogger,
  DESKTOP_GATEWAY_PASSWORD,
  GATEWAY_PASSWORD_HEADER_NAME,
  GATEWAY_TOKEN_HEADER_NAME,
  makeDesktopLayout,
  makeTemporaryDirectory,
  readMachineKey,
  requestOverTcp,
  sendOperation,
  setDesktopExtensionEnvironmentForTest,
  startAgentServingMachine,
  startDesktop,
  storeBearerToken,
  writeStandInServiceCurl,
  type AgentServingMachine,
  type DesktopLayout,
  type HttpAnswer,
  type KnownHost,
  type OperationAnswer,
  type RecordingLogger,
} from './support.js';

const AGENT_ID = 'agent-0123456789abcdef0123456789abcdef';
const ACCOUNT = 'alice@example.com';
const READ_PATH = '/gateway/https://slack.com/api/conversations.history?channel=C0481';
const WRITE_URL = 'https://slack.com/api/chat.postMessage';
const WRITE_PATH = `/gateway/${WRITE_URL}`;
const SLACK_MESSAGE = { channel: 'C0481', text: 'The build is green.' };
const JSON_HEADERS = { 'Content-Type': 'application/json' };
const NOTION_MCP_PATH = '/gateway/https://mcp.notion.com/mcp';

function makeGrant(overrides: Partial<LimitedGrant> = {}): LimitedGrant {
  const scope = overrides.scope ?? 'tracker-api';
  const account = overrides.account ?? ACCOUNT;
  return {
    request_id: 'request-71204',
    scope,
    account,
    permissions: ['tracker-write-issues'],
    implicit_permissions: ['tracker-session'],
    schemas: { [accountScopeKey(scope, account)]: buildAccountScopeSchema(scope, account) },
    remaining_uses: 2,
    granted_at: '2026-11-28T12:00:00.000Z',
    ...overrides,
  };
}

/** The definitions of a policy for a service the permission library does not ship. */
const TRACKER_SCHEMAS: JsonObject = {
  'tracker-api': { properties: { domain: { const: 'tracker.example.com' } }, required: ['domain'] },
  'tracker-session': { properties: { path: { const: '/session' } }, required: ['path'] },
  'tracker-write-issues': {
    properties: { method: { const: 'POST' }, path: { const: '/issues' } },
    required: ['method', 'path'],
  },
};

function matchOf(grant: LimitedGrant, method: string, url: string, account: string = ACCOUNT): Promise<string> {
  return decomposeRequest(new Request(url, { method }), { account }).then((request) =>
    matchLimitedGrant(grant, TRACKER_SCHEMAS, request, false)
  );
}

describe('the permission library a grant is read with', () => {
  it('is the copy latchkey reads a policy with', () => {
    const fromHere = createRequire(import.meta.url);
    const fromLatchkey = createRequire(fromHere.resolve('latchkey'));
    const packagePath = '@imbue-ai/detent/package.json';

    expect(realpathSync(fromHere.resolve(packagePath))).toBe(realpathSync(fromLatchkey.resolve(packagePath)));
  });
});

describe('how a request stands to a grant that holds for a number of requests', () => {
  it('is one of its uses when a chosen permission covers it', async () => {
    expect(await matchOf(makeGrant(), 'POST', 'https://tracker.example.com/issues')).toBe('USE');
  });

  it('is part of its handshake, and none of its uses, when an implicit permission covers it', async () => {
    expect(await matchOf(makeGrant(), 'POST', 'https://tracker.example.com/session')).toBe('HANDSHAKE');
  });

  it('is part of its handshake when a chosen permission covers it too', async () => {
    const grant = makeGrant({ permissions: ['any'] });

    expect(await matchOf(grant, 'GET', 'https://tracker.example.com/session')).toBe('HANDSHAKE');
    expect(await matchOf(grant, 'GET', 'https://tracker.example.com/anything')).toBe('USE');
  });

  it.each([
    { name: 'no permission of the grant covers', method: 'GET', url: 'https://tracker.example.com/issues' },
    { name: 'is outside the scope', method: 'POST', url: 'https://elsewhere.example.com/issues' },
  ])('is outside it when it $name', async ({ method, url }) => {
    expect(await matchOf(makeGrant(), method, url)).toBe('NONE');
  });

  it('is outside it when it is sent with another account', async () => {
    expect(await matchOf(makeGrant(), 'POST', 'https://tracker.example.com/issues', 'bob@example.com')).toBe('NONE');
  });

  it('is outside it when the grant names a permission nothing defines', async () => {
    const grant = makeGrant({ permissions: ['tracker-no-such-permission'], implicit_permissions: [] });

    expect(await matchOf(grant, 'POST', 'https://tracker.example.com/issues')).toBe('NONE');
  });
});

describe('the file of the grants that hold for a number of requests', () => {
  it('holds none where there is no file, and is removed with its last grant', () => {
    const location = machinePolicyLocation(makeTemporaryDirectory());
    const grant = makeGrant({ remaining_uses: 1 });

    expect(readLimitedGrants(location)).toEqual([]);
    writeLimitedGrants(location, [grant]);
    expect(readLimitedGrants(location)).toEqual([grant]);
    writeLimitedGrants(location, withUseTaken(readLimitedGrants(location), grant.request_id));

    expect(existsSync(location.limitedGrantsPath)).toBe(false);
  });

  it('takes one use of the grant that was used, and leaves every other as it is', () => {
    const used = makeGrant({ request_id: 'request-1', remaining_uses: 3 });
    const other = makeGrant({ request_id: 'request-2', remaining_uses: 1 });

    expect(withUseTaken([used, other], used.request_id)).toEqual([{ ...used, remaining_uses: 2 }, other]);
  });

  it('keeps the grant a request was answered with again in the place of the first', () => {
    const first = makeGrant({ request_id: 'request-1', remaining_uses: 1 });
    const other = makeGrant({ request_id: 'request-2' });
    const again = makeGrant({ request_id: 'request-1', remaining_uses: 5 });

    expect(withLimitedGrant([first, other], again)).toEqual([again, other]);
    expect(withLimitedGrant([other], again)).toEqual([other, again]);
  });

  it.each([
    { name: 'is not JSON', content: '{ not json' },
    { name: 'holds no list of grants', content: '{"grants": {}}' },
    { name: 'holds an entry that is no grant', content: '{"grants": [{"request_id": "request-1"}]}' },
    {
      name: 'holds a grant with a number of uses that is no whole number',
      content: JSON.stringify({ grants: [{ ...makeGrant(), remaining_uses: 1.5 }] }),
    },
  ])('is refused when it $name', ({ content }) => {
    const location = machinePolicyLocation(makeTemporaryDirectory());
    writeFileSync(location.limitedGrantsPath, content);

    expect(() => readLimitedGrants(location)).toThrow(PolicyFileError);
  });
});

/** A service the permission library ships, as latchkey names it, and the scope its account is granted under. */
interface AccountOfService {
  readonly serviceName: string;
  readonly scope: string;
}

const SLACK: AccountOfService = { serviceName: 'slack', scope: 'slack-api' };
const NOTION: AccountOfService = { serviceName: 'notion-mcp', scope: 'notion-mcp-api' };
/** The origin of a service a machine registers itself, which is granted under a scope named as the service is. */
const REGISTERED_ORIGIN = { domain: 'api.example.com', scheme: 'https' };
const REGISTERED: AccountOfService = {
  serviceName: 'custom_https_api_example_com',
  scope: 'custom_https_api_example_com',
};

/** What an agent files to ask for `permissions` of `service`. */
function requestBody(service: AccountOfService, permissions: readonly string[]): JsonObject {
  return {
    agent_id: AGENT_ID,
    rationale: 'To tell the channel the build is green.',
    type: 'predefined',
    payload: { scope: service.scope, permissions },
  };
}

/** The record a doorway answers the agent that filed a request with. */
function filedRecordOf(answer: HttpAnswer): StoredRequestRecord {
  expect(answer.status, answer.body).toBe(201);
  return JSON.parse(answer.body) as StoredRequestRecord;
}

/**
 * What the owner sends to grant `record` for `useLimit` requests, with `permissions` of the account of `service`,
 * and with the desktop `proxyDeviceId` put first on the service's route when one is named.
 */
function limitedGrantBody(
  record: StoredRequestRecord,
  service: AccountOfService,
  permissions: readonly string[],
  useLimit: number,
  proxyDeviceId: string | null = null
): JsonObject {
  return {
    request_id: record.request_id,
    grant: {
      scope: service.scope,
      account: ACCOUNT,
      permissions,
      ...(proxyDeviceId === null ? {} : { proxy_device_id: proxyDeviceId }),
    },
    use_limit: useLimit,
  };
}

interface ServingMachine extends AgentServingMachine {
  readonly limitedGrantsPath: string;
  /** File a request for the service the machine holds an account of, as an agent, and answer the record it was answered. */
  file(permissions: readonly string[]): Promise<StoredRequestRecord>;
  grantLimited(record: StoredRequestRecord, permissions: readonly string[], useLimit: number): Promise<OperationAnswer>;
}

/** A machine that serves agents and holds one account of `service`, under the policy it gives a machine that has none. */
async function startMachineHolding(service: AccountOfService): Promise<ServingMachine> {
  const machine = await startAgentServingMachine(undefined, writeStandInServiceCurl());
  const { latchkeyDirectory } = machine.layout;
  await storeBearerToken(latchkeyDirectory, readMachineKey(machine.layout), service.serviceName, ACCOUNT, 'xoxb-1');
  return {
    ...machine,
    limitedGrantsPath: machinePolicyLocation(latchkeyDirectory).limitedGrantsPath,
    file: async (permissions) =>
      filedRecordOf(await machine.asAgent('POST', '/permission-requests', requestBody(service, permissions))),
    grantLimited: (record, permissions, useLimit) =>
      machine.operate('requests/grant-limited', limitedGrantBody(record, service, permissions, useLimit)),
  };
}

function startMachineWithSlack(): Promise<ServingMachine> {
  return startMachineHolding(SLACK);
}

function postMessage(machine: ServingMachine): Promise<HttpAnswer> {
  return machine.asAgent('POST', WRITE_PATH, SLACK_MESSAGE, JSON_HEADERS);
}

/** Send Notion's MCP endpoint one JSON-RPC call, as an agent. */
function callNotion(machine: ServingMachine, method: string, params: JsonObject): Promise<HttpAnswer> {
  return machine.asAgent('POST', NOTION_MCP_PATH, { jsonrpc: '2.0', id: 1, method, params }, JSON_HEADERS);
}

describe('a machine whose owner granted a request for a number of requests', () => {
  it('lets that many requests through, refuses the next, and keeps the grant no longer', async () => {
    const machine = await startMachineWithSlack();
    const refusedBefore = await postMessage(machine);
    const granted = await machine.grantLimited(await machine.file(['slack-chat-write']), ['slack-chat-write'], 2);

    const statuses = [await postMessage(machine), await postMessage(machine), await postMessage(machine)].map(
      (answer) => answer.status
    );

    expect(refusedBefore.status).toBe(403);
    expect(granted.status, JSON.stringify(granted.body)).toBe(200);
    expect(statuses).toEqual([200, 200, 403]);
    expect(existsSync(machine.limitedGrantsPath)).toBe(false);
  });

  it('writes nothing of the grant into the policy, and answers it in the snapshot apart from the standing grants', async () => {
    const machine = await startMachineWithSlack();
    const policyPath = join(machine.layout.latchkeyDirectory, 'permissions.json');
    const policyBefore = readFileSync(policyPath, 'utf-8');

    const granted = await machine.grantLimited(await machine.file(['slack-chat-write']), ['slack-chat-write'], 2);

    expect(granted.body).toMatchObject({
      verdict: 'GRANTED',
      snapshot: {
        grants: [],
        limited_grants: [
          { scope: 'slack-api', account: ACCOUNT, permissions: ['slack-chat-write'], remaining_uses: 2 },
        ],
      },
    });
    expect(readFileSync(policyPath, 'utf-8')).toBe(policyBefore);
  });

  it('answers in the snapshot the uses a grant has left, and no grant once it has none', async () => {
    const machine = await startMachineWithSlack();
    await machine.grantLimited(await machine.file(['slack-chat-write']), ['slack-chat-write'], 2);

    await postMessage(machine);
    const afterOne = await machine.operate('snapshot');
    await postMessage(machine);
    const afterBoth = await machine.operate('snapshot');

    expect(afterOne.body).toMatchObject({ limited_grants: [{ remaining_uses: 1 }] });
    expect(afterBoth.body).toMatchObject({ limited_grants: [] });
  });

  it('answers no grant for a number of requests in the snapshot over a file of them that cannot be read', async () => {
    const machine = await startMachineWithSlack();
    writeFileSync(machine.limitedGrantsPath, '{ not json');

    const snapshot = await machine.operate('snapshot');

    expect(snapshot.status).toBe(200);
    expect(snapshot.body).toMatchObject({ limited_grants: [] });
    expect(machine.logger.lines.some((line) => line.includes('Answering no grant for a number of requests'))).toBe(true);
  });

  it('takes no use for a request no permission of the grant covers, which stays refused', async () => {
    const machine = await startMachineWithSlack();
    await machine.grantLimited(await machine.file(['slack-chat-write']), ['slack-chat-write'], 1);

    const read = await machine.asAgent('GET', READ_PATH);
    const write = await postMessage(machine);

    expect([read.status, write.status]).toEqual([403, 200]);
  });

  it('lets the handshake of the scope through while the grant has a use left, and takes none for it', async () => {
    const machine = await startMachineHolding(NOTION);
    const initialize = (): Promise<HttpAnswer> =>
      callNotion(machine, 'initialize', { protocolVersion: '2025-03-26', capabilities: {}, clientInfo: { name: 'agent' } });
    const search = (): Promise<HttpAnswer> =>
      callNotion(machine, 'tools/call', { name: 'notion-search', arguments: { query: 'release notes' } });
    const refusedBefore = await initialize();
    await machine.grantLimited(await machine.file(['notion-mcp-search']), ['notion-mcp-search'], 1);

    const whileHeld = [await initialize(), await initialize(), await search()];
    const onceSpent = [await search(), await initialize()];

    expect(refusedBefore.status).toBe(403);
    expect(whileHeld.map((answer) => answer.status)).toEqual([200, 200, 200]);
    expect(onceSpent.map((answer) => answer.status)).toEqual([403, 403]);
    expect(existsSync(machine.limitedGrantsPath)).toBe(false);
  });

  it('lets a request to a service the machine registered through, by the definition of the scope the grant holds', async () => {
    const machine = await startAgentServingMachine(undefined, writeStandInServiceCurl());
    const { latchkeyDirectory } = machine.layout;
    const location = machinePolicyLocation(latchkeyDirectory);
    const record = filedRecordOf(
      await machine.asAgent('POST', '/permission-requests', {
        agent_id: AGENT_ID,
        rationale: 'To read the things the service lists.',
        type: 'custom-service',
        payload: REGISTERED_ORIGIN,
      })
    );
    await machine.operate('services/register', REGISTERED_ORIGIN);
    await storeBearerToken(latchkeyDirectory, readMachineKey(machine.layout), REGISTERED.serviceName, ACCOUNT, 'token-1');
    const readThings = (): Promise<HttpAnswer> => machine.asAgent('GET', '/gateway/https://api.example.com/things');
    const refusedBefore = await readThings();

    const granted = await machine.operate('requests/grant-limited', limitedGrantBody(record, REGISTERED, ['any'], 1));
    const statuses = [await readThings(), await readThings()].map((answer) => answer.status);

    expect(granted.status, JSON.stringify(granted.body)).toBe(200);
    expect(readFileSync(location.permissionsPath, 'utf-8')).not.toContain(REGISTERED.scope);
    expect([refusedBefore.status, ...statuses]).toEqual([403, 200, 403]);
  });

  it('takes a use for a dry run, as for a request that is sent', async () => {
    const machine = await startMachineWithSlack();
    await machine.grantLimited(await machine.file(['slack-chat-write']), ['slack-chat-write'], 1);

    const dryRun = await machine.asAgent(
      'POST',
      '/latchkey/',
      {
        command: 'curl dry-run',
        params: {
          method: 'POST',
          url: WRITE_URL,
          headers: JSON_HEADERS,
          bodyBase64: Buffer.from(JSON.stringify(SLACK_MESSAGE), 'utf-8').toString('base64'),
        },
      },
      JSON_HEADERS
    );
    const write = await postMessage(machine);

    expect(dryRun.status, dryRun.body).toBe(200);
    expect(write.status).toBe(403);
    expect(existsSync(machine.limitedGrantsPath)).toBe(false);
  });

  it('takes no use for a request the policy allows', async () => {
    const machine = await startMachineWithSlack();
    const standing = await machine.operate('policy/grant', {
      scope: 'slack-api',
      account: ACCOUNT,
      permissions: ['slack-read-all'],
    });
    await machine.grantLimited(await machine.file(['slack-read-all', 'slack-chat-write']), ['slack-read-all', 'slack-chat-write'], 1);

    const reads = [await machine.asAgent('GET', READ_PATH), await machine.asAgent('GET', READ_PATH)];
    const writes = [await postMessage(machine), await postMessage(machine)];

    expect(standing.status).toBe(200);
    expect(reads.map((answer) => answer.status)).toEqual([200, 200]);
    expect(writes.map((answer) => answer.status)).toEqual([200, 403]);
  });

  it('lets only one of two requests that arrive together take the last use', async () => {
    const machine = await startMachineWithSlack();
    await machine.grantLimited(await machine.file(['slack-chat-write']), ['slack-chat-write'], 1);

    const answers = await Promise.all([postMessage(machine), postMessage(machine), postMessage(machine)]);

    expect(answers.map((answer) => answer.status).sort()).toEqual([200, 403, 403]);
  });

  it('refuses every request again once the account is revoked', async () => {
    const machine = await startMachineWithSlack();
    await machine.grantLimited(await machine.file(['slack-chat-write']), ['slack-chat-write'], 3);

    const revoked = await machine.operate('policy/revoke', { service: 'slack', account: ACCOUNT });
    const write = await postMessage(machine);

    expect(revoked.status).toBe(200);
    expect(write.status).toBe(403);
    expect(existsSync(machine.limitedGrantsPath)).toBe(false);
  });

  it('refuses a request it cannot hold to a file of grants that cannot be read, and says so in its log', async () => {
    const machine = await startMachineWithSlack();
    writeFileSync(machine.limitedGrantsPath, '{ not json');

    const write = await postMessage(machine);

    expect(write.status).toBe(403);
    expect(machine.logger.lines.some((line) => line.includes('could not be held to the grants beside it'))).toBe(true);
  });

  it('changes nothing when it refuses a grant over a file of grants that cannot be read', async () => {
    const machine = await startMachineWithSlack();
    const rulesPath = machinePolicyLocation(machine.layout.latchkeyDirectory).rulesPath;
    const record = await machine.file(['slack-chat-write']);
    writeFileSync(machine.limitedGrantsPath, '{ not json');
    const rulesBefore = readFileSync(rulesPath, 'utf-8');

    const refused = await machine.operate(
      'requests/grant-limited',
      limitedGrantBody(record, SLACK, ['slack-chat-write'], 1, 'host-3f9c')
    );
    const requests = await machine.operate('requests');

    expect(refused.status).toBe(500);
    expect(readFileSync(rulesPath, 'utf-8')).toBe(rulesBefore);
    expect(requests.body).toMatchObject({ pending: [{ request_id: record.request_id }], resolved: [] });
  });

  it('gives the request the verdict that `requests/resolve` gives it, once', async () => {
    const machine = await startMachineWithSlack();
    const record = await machine.file(['slack-chat-write']);

    const first = await machine.grantLimited(record, ['slack-chat-write'], 1);
    await postMessage(machine);
    const again = await machine.grantLimited(record, ['slack-chat-write'], 1);
    const denied = await machine.operate('requests/resolve', { request_id: record.request_id, verdict: 'DENIED' });

    expect([first.status, again.status, denied.status]).toEqual([200, 200, 409]);
    expect(denied.body).toMatchObject({ code: 'REQUEST_RESOLVED', verdict: 'GRANTED' });
    // The grant was used up before the request was granted again, and a request that has its verdict is given no second grant.
    expect(existsSync(machine.limitedGrantsPath)).toBe(false);
  });
});

interface StartedDesktop {
  readonly logger: RecordingLogger;
  readonly first: KnownHost;
  readonly second: KnownHost;
  /** Where the computer keeps the policy of `host`, and the grants beside it. */
  locationOf(host: KnownHost): PolicyLocation;
  /** Post a message to Slack through the agent listener, as a caller that presents `token`. */
  postMessage(token: string): Promise<HttpAnswer>;
  /** File a request for Slack as an agent of `host`, and grant it for one request. */
  grantOnce(host: KnownHost): Promise<OperationAnswer>;
  /** What the computer holds for `host`, as its owner reads it. */
  snapshotOf(host: KnownHost): Promise<OperationAnswer>;
}

/** A computer that keeps a policy for each of two local workspaces' hosts, and holds one Slack account for both. */
async function startDesktopWithTwoHosts(): Promise<StartedDesktop> {
  const bare = await makeDesktopLayout();
  const layout: DesktopLayout = {
    ...bare,
    configuration: {
      ...bare.configuration,
      latchkeyVariables: { ...bare.configuration.latchkeyVariables, LATCHKEY_CURL: writeStandInServiceCurl() },
    },
  };
  const { latchkeyDirectory, encryptionKey, hostsDirectory } = layout.configuration;
  const first = await addDesktopHost(layout, 'host-local-1');
  const second = await addDesktopHost(layout, 'host-local-2');
  await storeBearerToken(latchkeyDirectory, encryptionKey, 'slack', ACCOUNT, 'xoxb-1');
  const logger = createRecordingLogger();
  const doorway = await startDesktop(layout.configuration, logger);
  const agentPort = doorway.agentListenerAddress()?.port ?? 0;
  const asCaller = (token: string, method: string, path: string, body: unknown): Promise<HttpAnswer> =>
    requestOverTcp('127.0.0.1', agentPort, {
      method,
      path,
      headers: {
        ...JSON_HEADERS,
        [GATEWAY_PASSWORD_HEADER_NAME]: DESKTOP_GATEWAY_PASSWORD,
        [GATEWAY_TOKEN_HEADER_NAME]: token,
      },
      body: JSON.stringify(body),
    });
  return {
    logger,
    first,
    second,
    locationOf: (host) => hostPolicyLocation(hostsDirectory, host.hostId),
    postMessage: (token) => asCaller(token, 'POST', WRITE_PATH, SLACK_MESSAGE),
    grantOnce: async (host) => {
      const permissions = ['slack-chat-write'];
      const record = filedRecordOf(
        await asCaller(host.token, 'POST', '/permission-requests', requestBody(SLACK, permissions))
      );
      return sendOperation(
        doorway.ownerSocketPath(),
        'requests/grant-limited',
        limitedGrantBody(record, SLACK, permissions, 1),
        { 'X-Doorway-Host': host.hostId }
      );
    },
    snapshotOf: (host) =>
      sendOperation(doorway.ownerSocketPath(), 'snapshot', undefined, { 'X-Doorway-Host': host.hostId }),
  };
}

/** A token that names `policyPath` and is signed with nothing: what a caller without the computer's key can make. */
function forgeToken(policyPath: string): string {
  const encode = (value: unknown): string => Buffer.from(JSON.stringify(value), 'utf-8').toString('base64url');
  return `${encode({ alg: 'HS256', typ: 'JWT' })}.${encode({ permissionsConfig: policyPath })}.${encode('unsigned')}`;
}

describe('a computer whose owner granted a request of one workspace for one request', () => {
  beforeEach(() => {
    setDesktopExtensionEnvironmentForTest();
  });

  it('lets one request of that workspace through, and none of another workspace', async () => {
    const desktop = await startDesktopWithTwoHosts();
    const granted = await desktop.grantOnce(desktop.first);

    const ofAnother = await desktop.postMessage(desktop.second.token);
    const isKeptAfterAnother = existsSync(desktop.locationOf(desktop.first).limitedGrantsPath);
    const ofTheWorkspace = [await desktop.postMessage(desktop.first.token), await desktop.postMessage(desktop.first.token)];

    expect(granted.status, JSON.stringify(granted.body)).toBe(200);
    expect(ofAnother.status).toBe(403);
    expect(isKeptAfterAnother).toBe(true);
    expect(ofTheWorkspace.map((answer) => answer.status)).toEqual([200, 403]);
    expect(existsSync(desktop.locationOf(desktop.first).limitedGrantsPath)).toBe(false);
    expect(existsSync(desktop.locationOf(desktop.second).limitedGrantsPath)).toBe(false);
  });

  it('answers the grant in the snapshot of that workspace, and in no other', async () => {
    const desktop = await startDesktopWithTwoHosts();
    await desktop.grantOnce(desktop.first);

    const ofTheWorkspace = await desktop.snapshotOf(desktop.first);
    const ofAnother = await desktop.snapshotOf(desktop.second);

    expect(ofTheWorkspace.body).toMatchObject({
      limited_grants: [{ scope: 'slack-api', account: ACCOUNT, permissions: ['slack-chat-write'], remaining_uses: 1 }],
    });
    expect(ofAnother.body).toMatchObject({ limited_grants: [] });
  });

  it('answers a caller whose token it cannot verify before any grant is looked at', async () => {
    const desktop = await startDesktopWithTwoHosts();
    await desktop.grantOnce(desktop.first);

    const forged = await desktop.postMessage(forgeToken(desktop.first.policyPath));

    expect(forged.status).toBe(401);
    expect(readLimitedGrants(desktop.locationOf(desktop.first))).toHaveLength(1);
  });

  it('refuses a request of a workspace it cannot find the policy of, and says so in its log', async () => {
    const desktop = await startDesktopWithTwoHosts();
    // Whether the host has a machine of its own is read from this file, which a directory in its place fails.
    mkdirSync(join(dirname(desktop.first.policyPath), MACHINE_ENCRYPTION_KEY_FILENAME));

    const write = await desktop.postMessage(desktop.first.token);

    expect(write.status).toBe(403);
    expect(desktop.logger.lines.some((line) => line.includes('could not be held to the grants beside it'))).toBe(true);
  });
});
