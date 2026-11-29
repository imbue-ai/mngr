import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import * as http from 'node:http';
import * as net from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { beforeEach, describe, expect, it, vi } from 'vitest';

import type { MachineSnapshot, RequestsAnswer, StoredRequestRecord } from '../src/operations/types.js';
import { agentBaselinePolicy } from '../src/policy/baseline.js';
import type { JsonObject } from '../src/policy/json.js';
import { createRequestsFollowRoute, RequestChangeFeed } from '../src/requests/changes.js';
import { RequestStore } from '../src/requests/store.js';
import type { RunningDesktopDoorway } from '../src/running.js';
import type { DoorwayStatus } from '../src/status.js';
import {
  closeAfterTest,
  DESKTOP_DEVICE_ID,
  DESKTOP_GATEWAY_PASSWORD,
  GATEWAY_PASSWORD_HEADER_NAME,
  GATEWAY_TOKEN_HEADER_NAME,
  listenOnLoopback,
  MACHINE_GATEWAY_PASSWORD,
  makeDesktopLayout,
  makeMachineLayout,
  makeTemporaryDirectory,
  mintPermissionsToken,
  provisionMachine,
  requestOverSocket,
  requestOverTcp,
  sendOperation,
  setDesktopExtensionEnvironmentForTest,
  setEnvironmentForTest,
  startDesktop,
  startMachine,
  storeBearerToken,
  type DesktopLayout,
  type HttpAnswer,
  type OperationAnswer,
} from './support.js';

const AGENT_ID = 'agent-0123456789abcdef0123456789abcdef';
const LOCAL_HOST = 'host-local-1';
const OTHER_LOCAL_HOST = 'host-local-2';
const MACHINE_HOST = 'host-with-a-machine';
const ACCOUNT = 'alice@example.com';
const SHARED_PATH = join(tmpdir(), 'doorway-shared-48213');
const CHANGED_PERMISSION = 'latchkey-self-permission-requests-changed';

interface KnownHost {
  readonly hostId: string;
  readonly policyPath: string;
  /** The token a caller held to this host's policy presents. */
  readonly token: string;
}

interface StartedDesktop {
  readonly layout: DesktopLayout;
  readonly doorway: RunningDesktopDoorway;
  readonly agentPort: number;
  /** Send a request to the agent listener, held to the policy the token names. */
  asCaller(token: string, method: string, path: string, body?: unknown): Promise<HttpAnswer>;
  operate(hostId: string | null, operationPath: string, body?: unknown): Promise<OperationAnswer>;
  /** File a request as an agent of a workspace on this computer, and answer the record it was answered. */
  file(host: KnownHost, type: string, payload: unknown): Promise<StoredRequestRecord>;
}

/** The baseline every host starts from, with the permission that lets a machine say its requests changed. */
function machineHostPolicy(): JsonObject {
  const baseline = agentBaselinePolicy();
  return {
    rules: (baseline['rules'] as JsonObject[]).map((rule) =>
      'latchkey-self' in rule ? { 'latchkey-self': [...(rule['latchkey-self'] as string[]), CHANGED_PERMISSION] } : rule
    ),
    schemas: {
      ...(baseline['schemas'] as JsonObject),
      [CHANGED_PERMISSION]: {
        properties: { method: { const: 'POST' }, path: { const: '/permission-requests/changed' } },
        required: ['method', 'path'],
      },
    },
  };
}

/**
 * Give the computer a policy for one host. With `isMachine` the host's
 * directory records a machine of its own, and its policy lets that machine
 * say its requests changed.
 */
async function addHost(layout: DesktopLayout, hostId: string, isMachine = false): Promise<KnownHost> {
  const hostDirectory = join(layout.configuration.hostsDirectory, hostId);
  mkdirSync(hostDirectory, { recursive: true });
  const policyPath = join(hostDirectory, 'latchkey_permissions.json');
  writeFileSync(policyPath, JSON.stringify(isMachine ? machineHostPolicy() : agentBaselinePolicy()));
  writeFileSync(join(hostDirectory, 'permissions-format-version'), '1\n');
  if (isMachine) {
    writeFileSync(join(hostDirectory, 'machine_encryption_key'), 'the-key-of-that-machine\n');
  }
  const { latchkeyDirectory, encryptionKey } = layout.configuration;
  return { hostId, policyPath, token: await mintPermissionsToken(latchkeyDirectory, encryptionKey, policyPath) };
}

async function startDesktopWithHosts(): Promise<StartedDesktop & { readonly local: KnownHost; readonly machine: KnownHost }> {
  const layout = await makeDesktopLayout();
  const local = await addHost(layout, LOCAL_HOST);
  const machine = await addHost(layout, MACHINE_HOST, true);
  const doorway = await startDesktop(layout.configuration);
  const agentPort = doorway.agentListenerAddress()?.port ?? 0;
  const asCaller: StartedDesktop['asCaller'] = (token, method, path, body) =>
    requestOverTcp('127.0.0.1', agentPort, {
      method,
      path,
      headers: { [GATEWAY_PASSWORD_HEADER_NAME]: DESKTOP_GATEWAY_PASSWORD, [GATEWAY_TOKEN_HEADER_NAME]: token },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  return {
    layout,
    doorway,
    agentPort,
    local,
    machine,
    asCaller,
    operate: (hostId, operationPath, body) =>
      sendOperation(
        doorway.ownerSocketPath(),
        operationPath,
        body,
        hostId === null ? undefined : { 'X-Doorway-Host': hostId }
      ),
    file: async (host, type, payload) => {
      const answer = await asCaller(host.token, 'POST', '/permission-requests', {
        agent_id: AGENT_ID,
        rationale: 'To get the work done.',
        type,
        payload,
      });
      expect(answer.status, answer.body).toBe(201);
      return JSON.parse(answer.body) as StoredRequestRecord;
    },
  };
}

function pendingDirectoryOf(desktop: StartedDesktop): string {
  return join(desktop.layout.configuration.latchkeyDirectory, 'permission_requests', 'v3');
}

function listPendingIds(desktop: StartedDesktop): readonly string[] {
  const directory = pendingDirectoryOf(desktop);
  return existsSync(directory) ? readdirSync(directory).map((name) => name.replace(/\.json$/, '')) : [];
}

function errorOf(answer: HttpAnswer): string {
  return (JSON.parse(answer.body) as { error: string }).error;
}

function codeOf(answer: OperationAnswer): unknown {
  return (answer.body as { code?: unknown }).code;
}

async function listRequests(desktop: StartedDesktop, hostId: string): Promise<RequestsAnswer> {
  const answer = await desktop.operate(hostId, 'requests');
  expect(answer.status).toBe(200);
  return answer.body as RequestsAnswer;
}

interface FollowedChanges {
  readonly status: number;
  /** The lines the stream carried so far that say something, parsed. */
  readonly lines: readonly unknown[];
  waitForLines(count: number): Promise<void>;
  /** Resolves once the stream carried `count` blank lines, which say only that it is still open. */
  waitForQuietLines(count: number): Promise<void>;
  /** Resolves once the stream ended, with whether it ended whole and not cut off. */
  readonly ended: Promise<boolean>;
  close(): void;
}

/** Follow the changes to requests on a computer's owner side, as its backend does. */
function followChanges(ownerSocketPath: string): Promise<FollowedChanges> {
  return new Promise((resolve, reject) => {
    const request = http.request(
      { socketPath: ownerSocketPath, agent: false, method: 'GET', path: '/doorway/v1/requests/follow' },
      (response) => {
        const lines: unknown[] = [];
        const waiters: (() => void)[] = [];
        let quietLineCount = 0;
        let pending = '';
        response.setEncoding('utf-8');
        response.on('data', (chunk: string) => {
          pending += chunk;
          const parts = pending.split('\n');
          pending = parts.pop() ?? '';
          quietLineCount += parts.filter((line) => line === '').length;
          lines.push(...parts.filter((line) => line !== '').map((line) => JSON.parse(line) as unknown));
          waiters.splice(0).forEach((wake) => {
            wake();
          });
        });
        const waitUntil = async (isReached: () => boolean): Promise<void> => {
          while (!isReached()) {
            await new Promise<void>((wake) => {
              waiters.push(wake);
            });
          }
        };
        const ended = new Promise<boolean>((resolveEnded) => {
          response.once('close', () => {
            resolveEnded(response.complete);
          });
        });
        resolve({
          status: response.statusCode ?? 0,
          lines,
          waitForLines: (count) => waitUntil(() => lines.length >= count),
          waitForQuietLines: (count) => waitUntil(() => quietLineCount >= count),
          ended,
          close: () => {
            request.destroy();
          },
        });
      }
    );
    request.once('error', reject);
    request.end();
  });
}

beforeEach(() => {
  setDesktopExtensionEnvironmentForTest();
  // The extension file is held to the catalog and the verbs the doorway itself reads, so that the two can be compared.
  setEnvironmentForTest('DOORWAY_EXTENSION_DATA_DIRECTORY', fileURLToPath(new URL('../src/data/', import.meta.url)));
});

/** One request of each kind, as an agent of a workspace on this computer files it. */
const REQUEST_OF_EACH_KIND: readonly { readonly type: string; readonly payload: JsonObject }[] = [
  { type: 'predefined', payload: { scope: 'slack-api', permissions: ['slack-read-all'], account: ACCOUNT, proxy: true } },
  { type: 'predefined', payload: { scope: 'slack-api', permissions: ['any'] } },
  {
    type: 'custom-service',
    payload: { domain: 'API.Example.com', scheme: 'https', header: 'X-Api-Key: {token}', credential_instructions: 'In settings.' },
  },
  { type: 'file-sharing', payload: { path: `${SHARED_PATH}/my notes`, access: 'WRITE', sync: {} } },
  { type: 'remote-execution', payload: { program: 'rsync' } },
  { type: 'remote-execution', payload: {} },
  {
    type: 'workspace',
    payload: {
      permissions: ['minds-workspaces-read', 'minds-workspaces-destroy', 'minds-workspaces-recover'],
      target_workspace_id: 'agent-fedcba9876543210fedcba9876543210',
    },
  },
  { type: 'workspace', payload: { permissions: ['minds-workspaces-lifecycle', 'minds-workspaces-create'] } },
  { type: 'accounts', payload: {} },
];

describe('a request an agent of a workspace on this computer files', () => {
  it.each(REQUEST_OF_EACH_KIND)(
    'is kept as the gateway’s extension file keeps the same one: $type $payload',
    async ({ type, payload }) => {
      const desktop = await startDesktopWithHosts();
      const body = { agent_id: AGENT_ID, rationale: 'To get the work done.', type, payload };

      const kept = await desktop.file(desktop.local, type, payload);
      // The app files a request for a workspace with its own credentials, which the extension file answers.
      const byExtension = await desktop.asCaller(desktop.layout.adminToken, 'POST', '/permission-requests', {
        ...body,
        target: desktop.local.policyPath,
      });

      expect(byExtension.status, byExtension.body).toBe(201);
      const extensionRecord = JSON.parse(byExtension.body) as StoredRequestRecord;
      expect({ ...kept, request_id: '', created_at: '' }).toEqual({ ...extensionRecord, request_id: '', created_at: '' });
      expect(Object.keys(kept)).toEqual(Object.keys(extensionRecord));
      expect(kept.request_id).toMatch(/^[0-9a-f]{32}$/);
      expect(kept.target).toBe(desktop.local.policyPath);
      expect(JSON.parse(readFileSync(join(pendingDirectoryOf(desktop), `${kept.request_id}.json`), 'utf-8'))).toEqual(kept);
    }
  );

  it.each<{ name: string; body: unknown }>([
    { name: 'no agent', body: { rationale: 'r', type: 'accounts', payload: {} } },
    { name: 'an agent id that is none', body: { agent_id: 'nobody', rationale: 'r', type: 'accounts', payload: {} } },
    { name: 'a kind that is none', body: { agent_id: AGENT_ID, rationale: 'r', type: 'everything', payload: {} } },
    { name: 'no payload', body: { agent_id: AGENT_ID, rationale: 'r', type: 'accounts' } },
    { name: 'a member it does not take', body: { agent_id: AGENT_ID, rationale: 'r', type: 'accounts', payload: {}, effect: {} } },
    {
      name: 'a scope the catalog does not have',
      body: { agent_id: AGENT_ID, rationale: 'r', type: 'predefined', payload: { scope: 'nope-api', permissions: [] } },
    },
    {
      name: 'a permission of another scope',
      body: {
        agent_id: AGENT_ID,
        rationale: 'r',
        type: 'predefined',
        payload: { scope: 'slack-api', permissions: ['github-read-all'] },
      },
    },
    {
      name: 'a domain that is none',
      body: { agent_id: AGENT_ID, rationale: 'r', type: 'custom-service', payload: { domain: 'a_b.example', scheme: 'https' } },
    },
    {
      name: 'a header of the gateway’s own',
      body: {
        agent_id: AGENT_ID,
        rationale: 'r',
        type: 'custom-service',
        payload: { domain: 'api.example.com', scheme: 'https', header: 'X-Latchkey-Device: {token}' },
      },
    },
    {
      name: 'a path outside what this computer shares',
      body: { agent_id: AGENT_ID, rationale: 'r', type: 'file-sharing', payload: { path: '/etc/passwd', access: 'READ' } },
    },
    {
      name: 'a path with a step upwards',
      body: {
        agent_id: AGENT_ID,
        rationale: 'r',
        type: 'file-sharing',
        payload: { path: `${SHARED_PATH}/../elsewhere`, access: 'READ' },
      },
    },
    {
      name: 'an access that is neither',
      body: { agent_id: AGENT_ID, rationale: 'r', type: 'file-sharing', payload: { path: SHARED_PATH, access: 'ADMIN' } },
    },
    {
      name: 'a program that is a relative path',
      body: { agent_id: AGENT_ID, rationale: 'r', type: 'remote-execution', payload: { program: 'bin/rsync' } },
    },
    {
      name: 'a verb that is none',
      body: { agent_id: AGENT_ID, rationale: 'r', type: 'workspace', payload: { permissions: ['minds-workspaces-all'] } },
    },
    {
      name: 'a workspace whose id is none',
      body: {
        agent_id: AGENT_ID,
        rationale: 'r',
        type: 'workspace',
        payload: { permissions: ['minds-workspaces-destroy'], target_workspace_id: 'everyone' },
      },
    },
    { name: 'a payload of an accounts request', body: { agent_id: AGENT_ID, rationale: 'r', type: 'accounts', payload: { a: 1 } } },
  ])('is refused as the gateway’s extension file refuses the same one: $name', async ({ body }) => {
    const desktop = await startDesktopWithHosts();

    const refused = await desktop.asCaller(desktop.local.token, 'POST', '/permission-requests', body);
    const byExtension = await desktop.asCaller(desktop.layout.adminToken, 'POST', '/permission-requests', body);

    expect(refused.status).toBe(400);
    expect({ status: refused.status, error: errorOf(refused) }).toEqual({
      status: byExtension.status,
      error: errorOf(byExtension),
    });
    expect(listPendingIds(desktop)).toEqual([]);
  });

  it('is given its id by the doorway, and is written into no policy but its own', async () => {
    const desktop = await startDesktopWithHosts();
    const body = { agent_id: AGENT_ID, rationale: 'r', type: 'accounts', payload: {} };

    const withItsOwnId = await desktop.asCaller(desktop.local.token, 'POST', '/permission-requests', {
      ...body,
      request_id: 'chosen-by-the-agent',
    });
    const forAnotherPolicy = await desktop.asCaller(desktop.local.token, 'POST', '/permission-requests', {
      ...body,
      target: desktop.machine.policyPath,
    });

    expect([withItsOwnId.status, forAnotherPolicy.status]).toEqual([400, 403]);
    expect(errorOf(withItsOwnId)).toContain('request_id is assigned by the gateway');
    expect(listPendingIds(desktop)).toEqual([]);
  });

  it('is kept under the host’s own policy when the agent’s token names a link to it', async () => {
    const desktop = await startDesktopWithHosts();
    const { latchkeyDirectory, encryptionKey } = desktop.layout.configuration;
    const handlesDirectory = join(latchkeyDirectory, 'mngr_latchkey', 'permissions');
    mkdirSync(handlesDirectory, { recursive: true });
    const handlePath = join(handlesDirectory, 'an-opaque-handle.json');
    symlinkSync(desktop.local.policyPath, handlePath);
    const token = await mintPermissionsToken(latchkeyDirectory, encryptionKey, handlePath);

    const answer = await desktop.asCaller(token, 'POST', '/permission-requests', {
      agent_id: AGENT_ID,
      rationale: 'r',
      type: 'accounts',
      payload: {},
    });

    expect(answer.status).toBe(201);
    expect((JSON.parse(answer.body) as StoredRequestRecord).target).toBe(desktop.local.policyPath);
    expect((await listRequests(desktop, LOCAL_HOST)).pending).toHaveLength(1);
  });

  it('can be withdrawn by an agent of its workspace, and by no other workspace’s', async () => {
    const desktop = await startDesktopWithHosts();
    const other = await addHost(desktop.layout, OTHER_LOCAL_HOST);
    const record = await desktop.file(desktop.local, 'accounts', {});

    const byAnother = await desktop.asCaller(other.token, 'DELETE', `/permission-requests/${record.request_id}`);
    const byItsOwn = await desktop.asCaller(desktop.local.token, 'DELETE', `/permission-requests/${record.request_id}`);

    expect([byAnother.status, byItsOwn.status]).toEqual([404, 204]);
    expect(await listRequests(desktop, LOCAL_HOST)).toEqual({ pending: [], resolved: [] });
  });
});

describe('a request the doorway of a computer leaves to the gateway’s extension file', () => {
  it('is one a machine with no doorway forwards, which keeps the id that machine gave it', async () => {
    const desktop = await startDesktopWithHosts();

    const forwarded = await desktop.asCaller(desktop.machine.token, 'POST', '/permission-requests', {
      agent_id: AGENT_ID,
      rationale: 'r',
      type: 'accounts',
      payload: {},
      request_id: 'given-by-the-machine',
    });
    const withdrawn = await desktop.asCaller(desktop.machine.token, 'DELETE', '/permission-requests/given-by-the-machine');

    expect(forwarded.status).toBe(201);
    expect(JSON.parse(forwarded.body)).toMatchObject({
      request_id: 'given-by-the-machine',
      target: desktop.machine.policyPath,
    });
    expect(withdrawn.status).toBe(204);
  });

  it('is one of a host with the marker of a machine this computer leaves alone, and not one of a host whose key file is empty', async () => {
    const desktop = await startDesktopWithHosts();
    const leftAlone = await addHost(desktop.layout, 'host-left-alone');
    writeFileSync(join(desktop.layout.configuration.hostsDirectory, leftAlone.hostId, 'machine_newer'), '');
    const keyless = await addHost(desktop.layout, 'host-with-no-key');
    writeFileSync(join(desktop.layout.configuration.hostsDirectory, keyless.hostId, 'machine_encryption_key'), '');
    const body = { agent_id: AGENT_ID, rationale: 'r', type: 'accounts', payload: {}, request_id: 'given-by-the-machine' };

    const forwarded = await desktop.asCaller(leftAlone.token, 'POST', '/permission-requests', body);
    const filedHere = await desktop.asCaller(keyless.token, 'POST', '/permission-requests', body);

    expect([forwarded.status, filedHere.status]).toEqual([201, 400]);
    expect(JSON.parse(forwarded.body)).toMatchObject({ request_id: 'given-by-the-machine' });
    expect(errorOf(filedHere)).toContain('request_id is assigned by the gateway');
  });

  it('is one the app sends with its own credentials: its list, its stream and its approval', async () => {
    const desktop = await startDesktopWithHosts();
    const record = await desktop.file(desktop.local, 'accounts', {});
    const { adminToken } = desktop.layout;

    const listed = await desktop.asCaller(adminToken, 'GET', '/permission-requests');
    const approved = await desktop.asCaller(adminToken, 'POST', `/permission-requests/approve/${record.request_id}`);

    expect(listed.status).toBe(200);
    expect(listed.body.trim().split('\n').map((line) => (JSON.parse(line) as StoredRequestRecord).request_id)).toEqual([
      record.request_id,
    ]);
    expect(approved.status).toBe(200);
    expect(JSON.parse(readFileSync(desktop.local.policyPath, 'utf-8'))).toMatchObject({
      schemas: { 'minds-accounts-read': expect.any(Object) as JsonObject },
    });
  });
});

describe('the requests of a workspace on this computer, as its owner reads and answers them', () => {
  it('answers the requests of the host a call names, and no other workspace’s', async () => {
    const desktop = await startDesktopWithHosts();
    const other = await addHost(desktop.layout, OTHER_LOCAL_HOST);
    const mine = await desktop.file(desktop.local, 'file-sharing', { path: SHARED_PATH, access: 'READ' });
    const theirs = await desktop.file(other, 'predefined', { scope: 'slack-api', permissions: ['any'] });
    await desktop.asCaller(desktop.machine.token, 'POST', '/permission-requests', {
      agent_id: AGENT_ID,
      rationale: 'r',
      type: 'accounts',
      payload: {},
      request_id: 'given-by-the-machine',
    });
    await desktop.operate(OTHER_LOCAL_HOST, 'requests/resolve', { request_id: theirs.request_id, verdict: 'DENIED' });

    const ofMine = await listRequests(desktop, LOCAL_HOST);
    const ofTheirs = await listRequests(desktop, OTHER_LOCAL_HOST);
    const ofTheMachine = await desktop.operate(MACHINE_HOST, 'requests');
    const ofNoHost = await desktop.operate(null, 'requests');

    expect(ofMine).toEqual({
      pending: [
        {
          request_id: mine.request_id,
          agent_id: AGENT_ID,
          kind: 'file-sharing',
          payload: { path: SHARED_PATH, access: 'READ' },
          rationale: 'To get the work done.',
          created_at: mine.created_at,
          // A request filed with the computer it is for is addressed to whoever reads it there.
          devices: '*',
        },
      ],
      resolved: [],
    });
    expect(ofTheirs.pending).toEqual([]);
    expect(ofTheirs.resolved.map((verdict) => [verdict.request_id, verdict.verdict])).toEqual([
      [theirs.request_id, 'DENIED'],
    ]);
    expect([ofTheMachine.status, codeOf(ofTheMachine)]).toEqual([409, 'NOT_THIS_MACHINE']);
    expect([ofNoHost.status, codeOf(ofNoHost)]).toEqual([400, 'BAD_REQUEST']);
  });

  it('resolves a request of the host a call names, and knows none of another host', async () => {
    const desktop = await startDesktopWithHosts();
    await addHost(desktop.layout, OTHER_LOCAL_HOST);
    const record = await desktop.file(desktop.local, 'accounts', {});
    const body = { request_id: record.request_id, verdict: 'DENIED' };

    const underAnotherHost = await desktop.operate(OTHER_LOCAL_HOST, 'requests/resolve', body);
    const first = await desktop.operate(LOCAL_HOST, 'requests/resolve', body);
    const second = await desktop.operate(LOCAL_HOST, 'requests/resolve', body);
    const againUnderAnotherHost = await desktop.operate(OTHER_LOCAL_HOST, 'requests/resolve', body);
    const otherVerdict = await desktop.operate(LOCAL_HOST, 'requests/resolve', { ...body, verdict: 'GRANTED' });

    expect([underAnotherHost.status, codeOf(underAnotherHost)]).toEqual([404, 'UNKNOWN_REQUEST']);
    expect(first.status).toBe(200);
    expect(second).toEqual(first);
    expect([againUnderAnotherHost.status, codeOf(againUnderAnotherHost)]).toEqual([404, 'UNKNOWN_REQUEST']);
    expect(otherVerdict.body).toMatchObject({ code: 'REQUEST_RESOLVED', verdict: 'DENIED' });
    expect(listPendingIds(desktop)).toEqual([]);
  });

  it('grants a request for a service by writing the grant into the host’s policy', async () => {
    const desktop = await startDesktopWithHosts();
    const { latchkeyDirectory, encryptionKey } = desktop.layout.configuration;
    await storeBearerToken(latchkeyDirectory, encryptionKey, 'slack', ACCOUNT, 'token-33871');
    const record = await desktop.file(desktop.local, 'predefined', { scope: 'slack-api', permissions: ['slack-read-all'] });

    const answer = await desktop.operate(LOCAL_HOST, 'requests/resolve', {
      request_id: record.request_id,
      verdict: 'GRANTED',
      grant: { scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] },
    });

    expect(answer.status).toBe(200);
    const answered = answer.body as { snapshot: MachineSnapshot; verdict: string };
    expect(answered.verdict).toBe('GRANTED');
    expect(answered.snapshot.grants).toEqual([{ scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] }]);
    expect(answered.snapshot.grants_before_split).toBeNull();
    expect(answered.snapshot.policy_format).toBe('CURRENT');
    expect(readFileSync(join(desktop.layout.configuration.hostsDirectory, LOCAL_HOST, 'permissions-format-version'), 'utf-8')).toBe(
      '1\n'
    );
  });

  it('records the verdict of a request whose grant the extension file wrote, which removed it', async () => {
    const desktop = await startDesktopWithHosts();
    const granted = await desktop.file(desktop.local, 'file-sharing', { path: SHARED_PATH, access: 'READ' });
    const denied = await desktop.file(desktop.local, 'remote-execution', {});
    const { adminToken } = desktop.layout;

    // The two steps of an approval on this computer: the grant, by the handler the app has, and then the verdict.
    const approved = await desktop.asCaller(adminToken, 'POST', `/permission-requests/approve/${granted.request_id}`);
    const dropped = await desktop.asCaller(adminToken, 'DELETE', `/permission-requests/${denied.request_id}`);
    const pendingAfterwards = (await listRequests(desktop, LOCAL_HOST)).pending;
    const grantedVerdict = await desktop.operate(LOCAL_HOST, 'requests/resolve', {
      request_id: granted.request_id,
      verdict: 'GRANTED',
    });
    const deniedVerdict = await desktop.operate(LOCAL_HOST, 'requests/resolve', {
      request_id: denied.request_id,
      verdict: 'DENIED',
    });

    expect([approved.status, dropped.status]).toEqual([200, 204]);
    expect(pendingAfterwards).toEqual([]);
    expect([grantedVerdict.status, deniedVerdict.status]).toEqual([200, 200]);
    const snapshot = (grantedVerdict.body as { snapshot: MachineSnapshot }).snapshot;
    expect(snapshot.own_permissions).toEqual([
      { name: `minds-file-server-read-${DESKTOP_DEVICE_ID}:${SHARED_PATH}`, is_granted: true, is_defined: true },
    ]);
    expect((await listRequests(desktop, LOCAL_HOST)).resolved.map((verdict) => verdict.verdict).sort()).toEqual([
      'DENIED',
      'GRANTED',
    ]);
  });
});

describe('what a store of requests remembers of the records it listed', () => {
  function plantPending(latchkeyDirectory: string, requestId: string, target: string): string {
    const directory = join(latchkeyDirectory, 'permission_requests', 'v3');
    mkdirSync(directory, { recursive: true });
    const path = join(directory, `${requestId}.json`);
    writeFileSync(
      path,
      JSON.stringify({
        request_id: requestId,
        agent_id: AGENT_ID,
        rationale: 'To get the work done.',
        request_type: 'remote-execution',
        payload: {},
        target,
        effect: {},
        created_at: '2026-11-20T08:15:00.000Z',
      })
    );
    return path;
  }

  it('is the ones its caller kept, and none of another policy’s, which only the extension file removes', () => {
    const latchkeyDirectory = makeTemporaryDirectory();
    const ownPath = plantPending(latchkeyDirectory, 'of-a-local-workspace', '/policies/local.json');
    const otherPath = plantPending(latchkeyDirectory, 'of-a-machine-with-no-doorway', '/policies/machine.json');
    const store = new RequestStore(latchkeyDirectory);

    const listed = store.listPending((record) => record.target === '/policies/local.json');
    // As the extension file removes a record when it writes the grant, or drops the request.
    rmSync(ownPath);
    rmSync(otherPath);

    expect(listed.map((record) => record.request_id)).toEqual(['of-a-local-workspace']);
    expect(store.recallRemoved('of-a-local-workspace')?.target).toBe('/policies/local.json');
    expect(store.recallRemoved('of-a-machine-with-no-doorway')).toBeNull();
  });
});

describe('the stream of changes to requests', () => {
  it('carries a line for each time a machine says its requests changed, naming the host its credentials name', async () => {
    const desktop = await startDesktopWithHosts();
    const followed = await followChanges(desktop.doorway.ownerSocketPath());

    const told = await desktop.asCaller(desktop.machine.token, 'POST', '/permission-requests/changed');
    const toldAgain = await desktop.asCaller(desktop.machine.token, 'POST', '/permission-requests/changed', {});
    await followed.waitForLines(2);

    expect(followed.status).toBe(200);
    expect([told.status, told.body, toldAgain.status]).toEqual([204, '', 204]);
    expect(followed.lines).toEqual([{ host: MACHINE_HOST }, { host: MACHINE_HOST }]);
    followed.close();
  });

  it('carries the word of a machine’s own doorway, sent over what this computer announced to it', async () => {
    const desktop = await startDesktopWithHosts();
    const followed = await followChanges(desktop.doorway.ownerSocketPath());
    const machineLayout = makeMachineLayout();
    const machineDoorway = await startMachine(machineLayout);
    const machineAgentPort = await provisionMachine(machineLayout, machineDoorway);
    const announced = await sendOperation(machineLayout.configuration.ownerSocketPath, 'devices/announce', {
      device_id: DESKTOP_DEVICE_ID,
      hostname: 'laptop.local',
      // In place of the tunnel a desktop holds to its own gateway from the machine.
      port: desktop.agentPort,
      gateway_password: DESKTOP_GATEWAY_PASSWORD,
      permissions_override: desktop.machine.token,
    });

    const filed = await requestOverTcp('127.0.0.1', machineAgentPort, {
      method: 'POST',
      path: '/permission-requests',
      headers: { [GATEWAY_PASSWORD_HEADER_NAME]: MACHINE_GATEWAY_PASSWORD },
      body: JSON.stringify({ agent_id: AGENT_ID, rationale: 'r', type: 'accounts', payload: {} }),
    });
    await followed.waitForLines(1);

    expect([announced.status, filed.status]).toEqual([200, 201]);
    expect(followed.lines).toEqual([{ host: MACHINE_HOST }]);
    followed.close();
  });

  it('carries a line for each change to a request of a workspace on this computer', async () => {
    const desktop = await startDesktopWithHosts();
    const other = await addHost(desktop.layout, OTHER_LOCAL_HOST);
    const followed = await followChanges(desktop.doorway.ownerSocketPath());
    const alsoFollowed = await followChanges(desktop.doorway.ownerSocketPath());

    const resolved = await desktop.file(desktop.local, 'accounts', {});
    await desktop.operate(LOCAL_HOST, 'requests/resolve', { request_id: resolved.request_id, verdict: 'DENIED' });
    const withdrawn = await desktop.file(other, 'accounts', {});
    await desktop.asCaller(other.token, 'DELETE', `/permission-requests/${withdrawn.request_id}`);
    await followed.waitForLines(4);
    await alsoFollowed.waitForLines(4);

    const lines = [{ host: LOCAL_HOST }, { host: LOCAL_HOST }, { host: OTHER_LOCAL_HOST }, { host: OTHER_LOCAL_HOST }];
    expect(followed.lines).toEqual(lines);
    expect(alsoFollowed.lines).toEqual(lines);
    followed.close();
    alsoFollowed.close();
  });

  it('says nothing of a request that was refused, nor of a verdict that was already given', async () => {
    const desktop = await startDesktopWithHosts();
    const record = await desktop.file(desktop.local, 'accounts', {});
    await desktop.operate(LOCAL_HOST, 'requests/resolve', { request_id: record.request_id, verdict: 'DENIED' });
    const followed = await followChanges(desktop.doorway.ownerSocketPath());

    await desktop.asCaller(desktop.local.token, 'POST', '/permission-requests', { agent_id: 'nobody' });
    await desktop.operate(LOCAL_HOST, 'requests/resolve', { request_id: record.request_id, verdict: 'DENIED' });
    await desktop.operate(LOCAL_HOST, 'requests/resolve', { request_id: record.request_id, verdict: 'GRANTED' });
    await desktop.asCaller(desktop.local.token, 'DELETE', '/permission-requests/no-such-request');
    // A change that is told of, which arrives after whatever the four above would have sent.
    await desktop.file(desktop.local, 'accounts', {});
    await followed.waitForLines(1);

    expect(followed.lines).toEqual([{ host: LOCAL_HOST }]);
    followed.close();
  });

  it('ends whole when the doorway stops, and goes on for the others when one client closes it', async () => {
    const desktop = await startDesktopWithHosts();
    const closedEarly = await followChanges(desktop.doorway.ownerSocketPath());
    const followed = await followChanges(desktop.doorway.ownerSocketPath());
    closedEarly.close();
    await closedEarly.ended;

    await desktop.asCaller(desktop.machine.token, 'POST', '/permission-requests/changed');
    await followed.waitForLines(1);
    await desktop.doorway.stop();

    expect(await followed.ended).toBe(true);
    expect(followed.lines).toEqual([{ host: MACHINE_HOST }]);
  });

  it('writes a blank line to a stream with nothing to say, and ends it at once when the feed is closed', async () => {
    const feed = new RequestChangeFeed(20);
    const route = createRequestsFollowRoute(feed);
    const socketPath = join(makeTemporaryDirectory(), 'owner.sock');
    const server = closeAfterTest(
      http.createServer((request, response) => {
        void route(request, response, request.url ?? '');
      })
    );
    await new Promise<void>((resolve) => {
      server.listen(socketPath, resolve);
    });
    const followed = await followChanges(socketPath);

    await followed.waitForQuietLines(2);
    feed.publish(LOCAL_HOST);
    await followed.waitForLines(1);
    feed.close();

    expect(await followed.ended).toBe(true);
    expect(followed.lines).toEqual([{ host: LOCAL_HOST }]);
  });

  it('is followed with GET, on the owner side alone', async () => {
    const desktop = await startDesktopWithHosts();
    const headers = {
      [GATEWAY_PASSWORD_HEADER_NAME]: DESKTOP_GATEWAY_PASSWORD,
      [GATEWAY_TOKEN_HEADER_NAME]: desktop.layout.adminToken,
    };

    const posted = await requestOverSocket(desktop.doorway.ownerSocketPath(), {
      method: 'POST',
      path: '/doorway/v1/requests/follow',
      body: '{}',
    });
    const onAgentListener = await requestOverTcp('127.0.0.1', desktop.agentPort, {
      method: 'GET',
      path: '/doorway/v1/requests/follow',
      headers,
    });
    const operations = [];
    for (const path of ['requests', 'requests/resolve', 'policy/route']) {
      for (const method of ['GET', 'POST']) {
        operations.push(
          await requestOverTcp('127.0.0.1', desktop.agentPort, {
            method,
            path: `/doorway/v1/${path}`,
            headers: { ...headers, 'X-Doorway-Host': LOCAL_HOST },
            body: method === 'POST' ? '{}' : undefined,
          })
        );
      }
    }

    expect(posted.status).toBe(405);
    expect(onAgentListener.status).toBe(404);
    expect(operations.map((answer) => answer.status)).toEqual(operations.map(() => 404));
  });

  it('is not served by a machine, which tells its desktops instead', async () => {
    const layout = makeMachineLayout();
    await startMachine(layout);

    const answer = await requestOverSocket(layout.configuration.ownerSocketPath, {
      method: 'GET',
      path: '/doorway/v1/requests/follow',
    });

    expect(answer.status).toBe(404);
  });
});

describe('the word that requests changed, on a computer’s agent listener', () => {
  it('is taken from a caller held to a host’s policy alone, and only where that policy allows it', async () => {
    const desktop = await startDesktopWithHosts();
    const followed = await followChanges(desktop.doorway.ownerSocketPath());

    const fromTheApp = await desktop.asCaller(desktop.layout.adminToken, 'POST', '/permission-requests/changed');
    const notAllowed = await desktop.asCaller(desktop.local.token, 'POST', '/permission-requests/changed');
    const withGet = await desktop.asCaller(desktop.machine.token, 'GET', '/permission-requests/changed');
    await desktop.asCaller(desktop.machine.token, 'POST', '/permission-requests/changed');
    await followed.waitForLines(1);

    expect([fromTheApp.status, notAllowed.status, withGet.status]).toEqual([404, 403, 403]);
    expect(followed.lines).toEqual([{ host: MACHINE_HOST }]);
    followed.close();
  });
});

describe('a computer whose agent port was taken', () => {
  async function readStatus(ownerSocketPath: string): Promise<DoorwayStatus> {
    const answer = await requestOverSocket(ownerSocketPath, { method: 'GET', path: '/doorway/v1/status' });
    return JSON.parse(answer.body) as DoorwayStatus;
  }

  it('tries its agent listener again, and serves agents once the port is free', async () => {
    const occupier = net.createServer();
    const port = await listenOnLoopback(occupier);
    const layout = await makeDesktopLayout();
    // Only the wait before the retry is faked: every request below is a real one.
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const doorway = await startDesktop({ ...layout.configuration, agentListenPort: port });
      const socketPath = doorway.ownerSocketPath();
      expect((await readStatus(socketPath)).agent_listener).toEqual({ state: 'NOT_SERVING', reason: 'LISTEN_FAILED' });
      expect(doorway.agentListenerAddress()).toBeNull();

      await new Promise<void>((resolve) => occupier.close(() => resolve()));
      // Past the wait before the retry, which then binds the port for real.
      await vi.advanceTimersByTimeAsync(60_000);
      vi.useRealTimers();
      await vi.waitFor(
        async () => {
          expect((await readStatus(socketPath)).agent_listener).toEqual({ state: 'SERVING', reason: null });
        },
        { timeout: 10_000, interval: 20 }
      );

      expect(doorway.agentListenerAddress()).toEqual({ host: '127.0.0.1', port });
      const health = await requestOverTcp('127.0.0.1', port, {
        method: 'GET',
        path: '/',
        headers: {
          [GATEWAY_PASSWORD_HEADER_NAME]: DESKTOP_GATEWAY_PASSWORD,
          [GATEWAY_TOKEN_HEADER_NAME]: layout.adminToken,
        },
      });
      expect(health.status).toBe(200);
    } finally {
      vi.useRealTimers();
      occupier.close();
    }
  });

  it('stops trying when it is stopped', async () => {
    const occupier = net.createServer();
    const port = await listenOnLoopback(occupier);
    const layout = await makeDesktopLayout();
    try {
      const doorway = await startDesktop({ ...layout.configuration, agentListenPort: port });

      await doorway.stop();
      await new Promise<void>((resolve) => occupier.close(() => resolve()));

      expect(doorway.agentListenerAddress()).toBeNull();
      await expect(requestOverTcp('127.0.0.1', port, { method: 'GET', path: '/' })).rejects.toThrow();
    } finally {
      occupier.close();
    }
  });
});
