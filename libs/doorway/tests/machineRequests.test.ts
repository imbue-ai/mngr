import { existsSync, mkdirSync, readdirSync, readFileSync, statSync, writeFileSync } from 'node:fs';
import * as http from 'node:http';
import { join } from 'node:path';

import { describe, expect, it, vi } from 'vitest';

import { accountScopeKey, buildAccountScopeSchema } from '../src/policy/accountScopes.js';
import type {
  MachineRequest,
  MachineSnapshot,
  RequestsAnswer,
  StoredRequestRecord,
} from '../src/operations/types.js';
import { DesktopSignal } from '../src/requests/desktopSignal.js';
import type { RunningDoorway } from '../src/running.js';
import {
  closeAfterTest,
  createRecordingLogger,
  GATEWAY_PASSWORD_HEADER_NAME,
  listenOnLoopback,
  MACHINE_GATEWAY_PASSWORD,
  makeMachineLayout,
  makeTemporaryDirectory,
  provisionMachine,
  readMachineKey,
  requestOverTcp,
  sendOperation,
  startMachine,
  startStandInDesktop,
  storeBearerToken,
  writeMachineFile,
  writeStandInCurl,
  type HttpAnswer,
  type MachineLayout,
  type OperationAnswer,
  type RecordingLogger,
  type StandInDesktop,
} from './support.js';

const AGENT_ID = 'agent-0123456789abcdef0123456789abcdef';
const ACCOUNT = 'alice@example.com';
const DEVICE_ID = 'host-3f9c';
const CUSTOM_SERVICE = 'custom_https_api_example_com';
const REQUEST_ID_PATTERN = /^[0-9a-f]{32}$/;
const MILLISECONDS_PER_DAY = 24 * 60 * 60 * 1000;

interface ServingMachine {
  readonly layout: MachineLayout;
  readonly doorway: RunningDoorway;
  readonly logger: RecordingLogger;
  readonly policyPath: string;
  /** Send a request as an agent in the machine's container does: to the agent listener, with the gateway's password. */
  asAgent(
    method: string,
    path: string,
    body?: unknown,
    headers?: Readonly<Record<string, string>>
  ): Promise<HttpAnswer>;
  operate(operationPath: string, body?: unknown): Promise<OperationAnswer>;
  /** File a request as an agent, and answer the record it was answered. */
  file(type: string, payload: unknown, headers?: Readonly<Record<string, string>>): Promise<StoredRequestRecord>;
}

interface MachineOptions {
  /** Runs once the machine's directory is there and before its doorway starts. */
  readonly prepare?: (layout: MachineLayout) => void;
}

/** A machine whose doorway serves agents, under the policy it gives a machine that has none. */
async function startServingMachine(options: MachineOptions = {}): Promise<ServingMachine> {
  const bare = makeMachineLayout();
  const layout: MachineLayout = {
    ...bare,
    configuration: { ...bare.configuration, latchkeyVariables: { LATCHKEY_CURL: writeStandInCurl(200) } },
  };
  options.prepare?.(layout);
  const logger = createRecordingLogger();
  const doorway = await startMachine(layout, logger);
  const agentPort = await provisionMachine(layout, doorway);
  const asAgent: ServingMachine['asAgent'] = (method, path, body, headers = {}) =>
    requestOverTcp('127.0.0.1', agentPort, {
      method,
      path,
      headers: { [GATEWAY_PASSWORD_HEADER_NAME]: MACHINE_GATEWAY_PASSWORD, ...headers },
      body: body === undefined ? undefined : typeof body === 'string' ? body : JSON.stringify(body),
    });
  return {
    layout,
    doorway,
    logger,
    policyPath: join(layout.latchkeyDirectory, 'permissions.json'),
    asAgent,
    operate: (operationPath, body) => sendOperation(layout.configuration.ownerSocketPath, operationPath, body),
    file: async (type, payload, headers) => {
      const answer = await asAgent(
        'POST',
        '/permission-requests',
        { agent_id: AGENT_ID, rationale: 'To read the channel history.', type, payload },
        headers
      );
      expect(answer.status, answer.body).toBe(201);
      return JSON.parse(answer.body) as StoredRequestRecord;
    },
  };
}

/** A machine whose policy allows every request, so that what an answer says is what the doorway's own routes say. */
function startMachineThatAllowsEverything(): Promise<ServingMachine> {
  return startServingMachine({
    prepare: (layout) => {
      writeMachineFile(layout, 'permissions.json', JSON.stringify({ rules: [{ any: ['any'] }] }));
      writeMachineFile(layout, 'permissions-format-version', '2\n');
    },
  });
}

function pendingPathOf(machine: ServingMachine, requestId: string): string {
  return join(machine.layout.latchkeyDirectory, 'permission_requests', 'v3', `${requestId}.json`);
}

function verdictPathOf(machine: ServingMachine, requestId: string): string {
  return join(machine.layout.latchkeyDirectory, 'permission_requests', 'resolved', 'v1', `${requestId}.json`);
}

/** The machine's rules of where requests leave from, which its gateway creates with none in it. */
function readMachineRulesText(machine: ServingMachine): string {
  return readFileSync(join(machine.layout.latchkeyDirectory, 'proxyRules.json'), 'utf-8');
}

function errorOf(answer: HttpAnswer): string {
  return (JSON.parse(answer.body) as { error: string }).error;
}

async function listRequests(machine: ServingMachine): Promise<RequestsAnswer> {
  const answer = await machine.operate('requests');
  expect(answer.status).toBe(200);
  return answer.body as RequestsAnswer;
}

async function announceDesktop(machine: ServingMachine, desktop: StandInDesktop, deviceId = DEVICE_ID): Promise<void> {
  const announced = await machine.operate('devices/announce', {
    device_id: deviceId,
    hostname: 'laptop.local',
    port: desktop.port,
    gateway_password: 'desktop-password-40172',
    permissions_override: 'desktop-token-66310',
  });
  expect(announced.status).toBe(200);
}

async function storeAccount(machine: ServingMachine, serviceName: string, account: string): Promise<void> {
  await storeBearerToken(machine.layout.latchkeyDirectory, readMachineKey(machine.layout), serviceName, account, 't');
}

function codeOf(answer: OperationAnswer): unknown {
  return (answer.body as { code?: unknown }).code;
}

describe('filing a request with a machine', () => {
  it('keeps a request for a third-party service, and answers what it kept, with no desktop connected', async () => {
    const machine = await startServingMachine();

    const answer = await machine.asAgent('POST', '/permission-requests', {
      agent_id: AGENT_ID,
      rationale: 'To read the channel history.',
      type: 'predefined',
      payload: { scope: 'slack-api', permissions: ['slack-read-all'], account: ACCOUNT, proxy: true },
    });

    expect(answer.status).toBe(201);
    const record = JSON.parse(answer.body) as StoredRequestRecord;
    const ruleKey = accountScopeKey('slack-api', ACCOUNT);
    expect(record).toEqual({
      request_id: expect.stringMatching(REQUEST_ID_PATTERN) as string,
      agent_id: AGENT_ID,
      rationale: 'To read the channel history.',
      request_type: 'predefined',
      payload: { scope: 'slack-api', permissions: ['slack-read-all'], account: ACCOUNT, proxy: true },
      target: machine.policyPath,
      effect: {
        schemas: { [ruleKey]: buildAccountScopeSchema('slack-api', ACCOUNT) },
        rules: [{ [ruleKey]: ['slack-read-all'] }],
      },
      created_at: expect.stringMatching(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$/) as string,
    });
    // The id and what was asked come first, where a chat card reads them.
    expect(Object.keys(record).slice(0, 5)).toEqual(['request_id', 'agent_id', 'rationale', 'request_type', 'payload']);
    const path = pendingPathOf(machine, record.request_id);
    expect(JSON.parse(readFileSync(path, 'utf-8'))).toEqual(record);
    expect(statSync(path).mode & 0o777).toBe(0o600);
  });

  it.each<{ type: string; payload: unknown; kept: unknown }>([
    {
      type: 'predefined',
      payload: { scope: 'slack-api', permissions: ['any'] },
      kept: { scope: 'slack-api', permissions: ['any'], account: null },
    },
    {
      type: 'custom-service',
      payload: { domain: 'API.Example.com', scheme: 'HTTPS', header: 'X-Api-Key: {token}' },
      kept: {
        domain: 'api.example.com',
        scheme: 'https',
        login: null,
        header: 'X-Api-Key: {token}',
        credential_instructions: null,
      },
    },
    {
      type: 'file-sharing',
      payload: { path: '~/notes', access: 'WRITE', sync: {} },
      kept: { path: '~/notes', access: 'WRITE', sync: { conflict: 'NEWER' } },
    },
    { type: 'remote-execution', payload: { program: 'rsync' }, kept: { program: 'rsync' } },
    {
      type: 'workspace',
      payload: { permissions: ['minds-workspaces-read'] },
      kept: { permissions: ['minds-workspaces-read'], target_workspace_id: null },
    },
    { type: 'accounts', payload: {}, kept: {} },
  ])('keeps a $type request as pending, with nothing to write as it was filed', async ({ type, payload, kept }) => {
    const machine = await startServingMachine();

    const record = await machine.file(type, payload);

    expect(record.request_type).toBe(type);
    expect(record.payload).toEqual(kept);
    expect(record.effect).toEqual({});
    expect((await listRequests(machine)).pending.map((request) => request.request_id)).toEqual([record.request_id]);
  });

  it.each<{ header: string | null; devices: unknown }>([
    { header: null, devices: '*' },
    { header: '*', devices: '*' },
    { header: 'host-3f9c', devices: ['host-3f9c'] },
    { header: ' host-3f9c , host-77aa,host-3f9c ', devices: ['host-3f9c', 'host-77aa'] },
  ])('keeps the computers a request for a computer was addressed to: $header', async ({ header, devices }) => {
    const machine = await startServingMachine();
    const headers: Readonly<Record<string, string>> = header === null ? {} : { 'X-Latchkey-Device': header };

    const forComputer = await machine.file('accounts', {}, headers);
    const forService = await machine.file('predefined', { scope: 'slack-api', permissions: ['any'] }, headers);

    expect(forComputer.devices).toEqual(devices);
    expect(forService).not.toHaveProperty('devices');
    const listed = (await listRequests(machine)).pending;
    expect(listed.map((request) => request.devices)).toEqual([devices, null]);
  });

  it('refuses a device header that names every computer and one of them', async () => {
    const machine = await startServingMachine();

    const answer = await machine.asAgent(
      'POST',
      '/permission-requests',
      { agent_id: AGENT_ID, rationale: 'r', type: 'accounts', payload: {} },
      { 'X-Latchkey-Device': '*,host-3f9c' }
    );

    expect(answer.status).toBe(400);
    expect(errorOf(answer)).toContain('X-Latchkey-Device');
  });

  it.each<{ name: string; body: unknown; status: number; error: string }>([
    { name: 'an empty body', body: '', status: 400, error: 'expected a JSON object, got empty body' },
    { name: 'a body that is not JSON', body: '{ not json', status: 400, error: 'not valid JSON' },
    { name: 'a body that is no object', body: '["predefined"]', status: 400, error: 'expected a JSON object' },
    {
      name: 'an id of the caller’s own',
      body: { agent_id: AGENT_ID, rationale: 'r', type: 'accounts', payload: {}, request_id: 'my-own-id' },
      status: 400,
      error: 'request_id is assigned by the gateway',
    },
    {
      name: 'another policy to write the grant into',
      body: { agent_id: AGENT_ID, rationale: 'r', type: 'accounts', payload: {}, target: '/root/.latchkey/other.json' },
      status: 403,
      error: 'only the desktop client may file a permission request against another permissions file',
    },
    {
      name: 'a scope no service of the machine has',
      body: { agent_id: AGENT_ID, rationale: 'r', type: 'predefined', payload: { scope: 'nope-api', permissions: [] } },
      status: 400,
      error: "payload.'scope' 'nope-api' is not a known service scope in the catalog.",
    },
    {
      name: 'a reason that holds half of a surrogate pair',
      body: '{"agent_id":"' + AGENT_ID + '","rationale":"cut short \\ud83d here","type":"accounts","payload":{}}',
      status: 400,
      error: 'a string holds half of a surrogate pair',
    },
  ])('refuses $name, and keeps nothing', async ({ body, status, error }) => {
    const machine = await startServingMachine();

    const answer = await machine.asAgent('POST', '/permission-requests', body);

    expect(answer.status).toBe(status);
    expect(errorOf(answer)).toContain(error);
    expect((await listRequests(machine)).pending).toEqual([]);
  });

  it('takes a request for a service the machine registered itself, by the scope of its registration', async () => {
    const machine = await startServingMachine();
    await machine.operate('services/register', { domain: 'api.example.com', scheme: 'https' });

    const record = await machine.file('predefined', { scope: CUSTOM_SERVICE, permissions: ['any'], account: '' });

    expect(record.payload).toEqual({ scope: CUSTOM_SERVICE, permissions: ['any'], account: '' });
  });
});

describe('withdrawing a request from a machine', () => {
  it('removes the pending request, and records no verdict', async () => {
    const machine = await startServingMachine();
    const record = await machine.file('accounts', {});

    const withdrawn = await machine.asAgent('DELETE', `/permission-requests/${record.request_id}`);
    const again = await machine.asAgent('DELETE', `/permission-requests/${record.request_id}`);

    expect(withdrawn.status).toBe(204);
    expect(again.status).toBe(404);
    expect(errorOf(again)).toBe(`Permission request '${record.request_id}' not found.`);
    expect(existsSync(pendingPathOf(machine, record.request_id))).toBe(false);
    expect(await listRequests(machine)).toEqual({ pending: [], resolved: [] });
  });

  it('refuses an id that is not one, where the policy lets the request through', async () => {
    const machine = await startMachineThatAllowsEverything();

    const answer = await machine.asAgent('DELETE', '/permission-requests/not%20an%20id');

    expect(answer.status).toBe(400);
    expect(errorOf(answer)).toContain('Invalid request_id');
  });
});

describe('what an agent reads from a machine', () => {
  it('answers the policy the machine holds the agent to, with no desktop connected', async () => {
    const machine = await startServingMachine();

    const answer = await machine.asAgent('GET', '/permissions/self');

    expect(answer.status).toBe(200);
    expect(JSON.parse(answer.body)).toEqual(JSON.parse(readFileSync(machine.policyPath, 'utf-8')));
  });

  it('leaves a read of the policy a computer holds the agent to for that computer to answer', async () => {
    const machine = await startServingMachine();
    const desktop = await startStandInDesktop({ status: 200 });
    await announceDesktop(machine, desktop);

    const answer = await machine.asAgent('GET', '/permissions/self', undefined, { 'X-Latchkey-Device': DEVICE_ID });

    expect(answer.status).toBe(200);
    expect(desktop.received).toEqual([
      {
        method: 'GET',
        target: '/permissions/self',
        password: 'desktop-password-40172',
        token: 'desktop-token-66310',
        body: '',
      },
    ]);
  });

  it('answers what a service offers from its own catalog, with the permission that covers a scope first', async () => {
    const machine = await startServingMachine();
    await machine.operate('services/register', { domain: 'api.example.com', scheme: 'https' });

    const slack = await machine.asAgent('GET', '/permissions/available/slack');
    const registered = await machine.asAgent('GET', `/permissions/available/${CUSTOM_SERVICE}`);
    const unknown = await machine.asAgent('GET', '/permissions/available/nope');

    expect(slack.status).toBe(200);
    const scopes = JSON.parse(slack.body) as {
      scope: string;
      display_name: string;
      permissions: { name: string; description: string }[];
    }[];
    expect(scopes.map((scope) => [scope.scope, scope.display_name])).toEqual([['slack-api', 'Slack']]);
    expect(scopes[0]?.permissions.slice(0, 2).map((permission) => permission.name)).toEqual(['any', 'slack-read-all']);
    expect(JSON.parse(registered.body)).toEqual([
      {
        scope: CUSTOM_SERVICE,
        display_name: 'https://api.example.com',
        description: 'Requests to https://api.example.com/.',
        permissions: [{ name: 'any', description: expect.any(String) as string }],
      },
    ]);
    expect(unknown.status).toBe(404);
    expect(errorOf(unknown)).toBe("No permission catalog entry for service 'nope'.");
  });

  it('marks the permission every grant under a scope carries', async () => {
    const machine = await startServingMachine();

    const answer = await machine.asAgent('GET', '/permissions/available/notion-mcp');

    const permissions = (JSON.parse(answer.body) as { permissions: { name: string; is_implicit?: boolean }[] }[]).flatMap(
      (scope) => scope.permissions
    );
    expect(permissions.filter((permission) => permission.is_implicit === true).map((permission) => permission.name)).toEqual(
      ['notion-mcp-session']
    );
  });
});

describe('the routes of a machine’s agent side', () => {
  it('serves no other route under the two prefixes, and forwards none of them to a desktop', async () => {
    const machine = await startMachineThatAllowsEverything();
    const desktop = await startStandInDesktop({ status: 200 });
    await announceDesktop(machine, desktop);
    const record = await machine.file('accounts', {});
    await desktop.waitForRequests(1);

    const answers = [
      await machine.asAgent('GET', '/permission-requests'),
      await machine.asAgent('GET', '/permission-requests?follow=true'),
      await machine.asAgent('POST', `/permission-requests/approve/${record.request_id}`, {}),
      await machine.asAgent('POST', '/permission-requests/changed'),
      await machine.asAgent('GET', `/permission-requests/${record.request_id}`),
      await machine.asAgent('GET', `/permissions?path=${encodeURIComponent(machine.policyPath)}`),
      await machine.asAgent('GET', '/permissions/available'),
      await machine.asAgent('POST', '/permissions/self'),
      await machine.asAgent('POST', `/permissions/rules?path=${encodeURIComponent(machine.policyPath)}&rule_key=any`, {
        permissions: ['any'],
      }),
      await machine.asAgent('DELETE', `/permissions/rules?path=${encodeURIComponent(machine.policyPath)}&rule_key=any`),
    ];

    expect(answers.map((answer) => answer.status)).toEqual(answers.map(() => 404));
    // The one request the desktop was sent is the word that the machine's requests changed.
    expect(desktop.received.map((request) => `${String(request.method)} ${String(request.target)}`)).toEqual([
      'POST /permission-requests/changed',
    ]);
    expect(existsSync(pendingPathOf(machine, record.request_id))).toBe(true);
    expect(JSON.parse(readFileSync(machine.policyPath, 'utf-8'))).toMatchObject({ rules: [{ any: ['any'] }] });
  });

  it('refuses an invalid service name itself, where the policy lets the request through', async () => {
    const machine = await startMachineThatAllowsEverything();

    const answer = await machine.asAgent('GET', '/permissions/available/Not_A_Name');

    expect(answer.status).toBe(400);
    expect(errorOf(answer)).toContain('Invalid service name');
  });

  it('forwards the Studio API’s routes and the list of desktops as before, under the policy it seeds', async () => {
    const machine = await startServingMachine();
    const desktop = await startStandInDesktop({ status: 200 });
    await announceDesktop(machine, desktop);

    const forwarded = await machine.asAgent('GET', '/minds-api-proxy/api/v1/workspaces?limit=2');
    const devices = await machine.asAgent('GET', '/devices');

    expect(forwarded.status).toBe(200);
    expect(desktop.received).toEqual([
      {
        method: 'GET',
        target: '/minds-api-proxy/api/v1/workspaces?limit=2',
        password: 'desktop-password-40172',
        token: 'desktop-token-66310',
        body: '',
      },
    ]);
    expect((JSON.parse(devices.body) as { devices: { device_id: string }[] }).devices).toEqual([
      expect.objectContaining({ device_id: DEVICE_ID }),
    ]);
  });

  it('lets an agent reach nothing its policy does not name', async () => {
    const machine = await startServingMachine();

    const answers = [
      await machine.asAgent('GET', '/permission-requests'),
      await machine.asAgent('POST', '/permission-requests/approve/some-request', {}),
      await machine.asAgent('POST', '/permission-requests/changed'),
      await machine.asAgent('GET', `/permissions?path=${encodeURIComponent(machine.policyPath)}`),
      await machine.asAgent('POST', `/permissions/rules?path=${encodeURIComponent(machine.policyPath)}&rule_key=any`, {
        permissions: ['any'],
      }),
      await machine.asAgent('GET', '/doorway/v1/requests'),
      await machine.asAgent('POST', '/doorway/v1/requests/resolve', { request_id: 'r', verdict: 'GRANTED' }),
      await machine.asAgent('POST', '/doorway/v1/policy/route', { service: 'slack', route: ['self'] }),
      await machine.asAgent('GET', '/doorway/v1/requests/follow'),
    ];

    expect(answers.map((answer) => answer.status)).toEqual(answers.map(() => 403));
  });
});

describe('the requests a machine’s owner reads', () => {
  it('answers the pending requests oldest first, and the verdicts of the last day', async () => {
    const machine = await startServingMachine();
    const first = await machine.file('predefined', { scope: 'slack-api', permissions: ['slack-read-all'] });
    const second = await machine.file('file-sharing', { path: '/home/me/notes', access: 'READ' }, {
      'X-Latchkey-Device': DEVICE_ID,
    });
    const denied = await machine.file('accounts', {});
    await machine.operate('requests/resolve', { request_id: denied.request_id, verdict: 'DENIED' });
    // A verdict given two days ago is still kept, and is no longer answered.
    const resolvedDirectory = join(machine.layout.latchkeyDirectory, 'permission_requests', 'resolved', 'v1');
    writeFileSync(
      join(resolvedDirectory, 'an-older-request.json'),
      JSON.stringify({
        request_id: 'an-older-request',
        agent_id: AGENT_ID,
        kind: 'accounts',
        verdict: 'GRANTED',
        resolved_at: new Date(Date.now() - 2 * MILLISECONDS_PER_DAY).toISOString(),
        target: machine.policyPath,
      })
    );

    const listed = await listRequests(machine);

    const expectedPending: MachineRequest[] = [
      {
        request_id: first.request_id,
        agent_id: AGENT_ID,
        kind: 'predefined',
        payload: { scope: 'slack-api', permissions: ['slack-read-all'], account: null },
        rationale: 'To read the channel history.',
        created_at: first.created_at,
        devices: null,
      },
      {
        request_id: second.request_id,
        agent_id: AGENT_ID,
        kind: 'file-sharing',
        payload: { path: '/home/me/notes', access: 'READ' },
        rationale: 'To read the channel history.',
        created_at: second.created_at,
        devices: [DEVICE_ID],
      },
    ];
    expect(listed).toEqual({
      pending: expectedPending,
      resolved: [
        {
          request_id: denied.request_id,
          agent_id: AGENT_ID,
          kind: 'accounts',
          verdict: 'DENIED',
          resolved_at: expect.any(String) as string,
        },
      ],
    });
    expect(existsSync(join(resolvedDirectory, 'an-older-request.json'))).toBe(true);
  });

  it('is sent with GET, and passes a file that is no request over', async () => {
    const machine = await startServingMachine();
    const record = await machine.file('accounts', {});
    writeFileSync(join(machine.layout.latchkeyDirectory, 'permission_requests', 'v3', 'stray.json'), '{ not a request');

    const posted = await machine.operate('requests', {});

    expect([posted.status, codeOf(posted)]).toEqual([400, 'BAD_REQUEST']);
    expect((await listRequests(machine)).pending.map((request) => request.request_id)).toEqual([record.request_id]);
  });

  it('passes over a file whose content names another request than the file does, and follows its id nowhere', async () => {
    const strayId = '../../x';
    const machine = await startServingMachine({
      prepare: (layout) => {
        const policyPath = join(layout.latchkeyDirectory, 'permissions.json');
        writeMachineFile(
          layout,
          'permission_requests/v3/a.json',
          JSON.stringify({
            request_id: strayId,
            agent_id: AGENT_ID,
            rationale: 'To read the accounts.',
            request_type: 'accounts',
            payload: {},
            target: policyPath,
            effect: {},
            created_at: new Date().toISOString(),
          })
        );
        writeMachineFile(
          layout,
          'permission_requests/resolved/v1/b.json',
          JSON.stringify({
            request_id: strayId,
            agent_id: AGENT_ID,
            kind: 'accounts',
            verdict: 'DENIED',
            resolved_at: new Date().toISOString(),
            target: policyPath,
          })
        );
        // Where the pending request of that id would be, were the id followed.
        writeMachineFile(layout, 'x.json', 'not a request of this machine');
      },
    });
    const requestsDirectory = join(machine.layout.latchkeyDirectory, 'permission_requests');

    expect(await listRequests(machine)).toEqual({ pending: [], resolved: [] });
    for (const requestId of ['a', 'b']) {
      const resolved = await machine.operate('requests/resolve', { request_id: requestId, verdict: 'DENIED' });
      expect([resolved.status, codeOf(resolved)]).toEqual([404, 'UNKNOWN_REQUEST']);
    }

    expect(readFileSync(join(machine.layout.latchkeyDirectory, 'x.json'), 'utf-8')).toBe('not a request of this machine');
    expect(readdirSync(requestsDirectory).sort()).toEqual(['resolved', 'v3']);
    expect(readdirSync(join(requestsDirectory, 'v3'))).toEqual(['a.json']);
    expect(readdirSync(join(requestsDirectory, 'resolved', 'v1'))).toEqual(['b.json']);
  });
});

describe('requests/resolve', () => {
  it('denies a request: the verdict is kept, the pending request is gone, and a second delivery answers the same', async () => {
    const machine = await startServingMachine();
    const record = await machine.file('predefined', { scope: 'slack-api', permissions: ['slack-read-all'] });
    const policyBefore = readFileSync(machine.policyPath, 'utf-8');
    const body = { request_id: record.request_id, verdict: 'DENIED' };

    const first = await machine.operate('requests/resolve', body);
    const second = await machine.operate('requests/resolve', body);

    expect(first.status).toBe(200);
    expect(first.body).toEqual({ snapshot: expect.any(Object) as MachineSnapshot, verdict: 'DENIED' });
    expect(second).toEqual(first);
    expect(existsSync(pendingPathOf(machine, record.request_id))).toBe(false);
    expect(JSON.parse(readFileSync(verdictPathOf(machine, record.request_id), 'utf-8'))).toEqual({
      request_id: record.request_id,
      agent_id: AGENT_ID,
      kind: 'predefined',
      verdict: 'DENIED',
      resolved_at: expect.any(String) as string,
      target: machine.policyPath,
    });
    expect(statSync(verdictPathOf(machine, record.request_id)).mode & 0o777).toBe(0o600);
    expect(readFileSync(machine.policyPath, 'utf-8')).toBe(policyBefore);
  });

  it('refuses the other verdict for a request that has one, and says which it has', async () => {
    const machine = await startServingMachine();
    const record = await machine.file('accounts', {});
    await machine.operate('requests/resolve', { request_id: record.request_id, verdict: 'GRANTED' });

    const other = await machine.operate('requests/resolve', { request_id: record.request_id, verdict: 'DENIED' });

    expect(other).toEqual({
      status: 409,
      body: { code: 'REQUEST_RESOLVED', error: expect.any(String) as string, detail: null, verdict: 'GRANTED' },
    });
    expect((await listRequests(machine)).resolved.map((verdict) => verdict.verdict)).toEqual(['GRANTED']);
  });

  it('grants a request for a service by writing the grant and the route with the verdict', async () => {
    const machine = await startServingMachine();
    await storeAccount(machine, 'slack', ACCOUNT);
    const record = await machine.file('predefined', {
      scope: 'slack-api',
      permissions: ['slack-read-all'],
      proxy: true,
    });
    const body = {
      request_id: record.request_id,
      verdict: 'GRANTED',
      grant: { scope: 'slack-api', account: ACCOUNT, permissions: ['slack-chat-read'], proxy_device_id: DEVICE_ID },
    };

    const first = await machine.operate('requests/resolve', body);
    const policyAfterFirst = readFileSync(machine.policyPath, 'utf-8');
    const second = await machine.operate('requests/resolve', body);

    expect(first.status).toBe(200);
    const answered = first.body as { snapshot: MachineSnapshot; verdict: string };
    expect(answered.verdict).toBe('GRANTED');
    expect(answered.snapshot.grants).toEqual([
      { scope: 'slack-api', account: ACCOUNT, permissions: ['slack-chat-read'] },
    ]);
    expect(answered.snapshot.routes).toEqual([{ service: 'slack', route: [DEVICE_ID, 'self'] }]);
    expect(second).toEqual(first);
    expect(readFileSync(machine.policyPath, 'utf-8')).toBe(policyAfterFirst);
    expect(await listRequests(machine)).toMatchObject({ pending: [], resolved: [{ verdict: 'GRANTED' }] });
  });

  it('grants a request for a service the machine registered, under the scope of its registration', async () => {
    const machine = await startServingMachine();
    const record = await machine.file('custom-service', { domain: 'api.example.com', scheme: 'https' });
    const grant = { scope: CUSTOM_SERVICE, account: '', permissions: ['any'] };

    const beforeRegistration = await machine.operate('requests/resolve', {
      request_id: record.request_id,
      verdict: 'GRANTED',
      grant,
    });
    await machine.operate('services/register', { domain: 'api.example.com', scheme: 'https' });
    await storeAccount(machine, CUSTOM_SERVICE, '');
    const granted = await machine.operate('requests/resolve', { request_id: record.request_id, verdict: 'GRANTED', grant });

    expect([beforeRegistration.status, codeOf(beforeRegistration)]).toEqual([404, 'UNKNOWN_SERVICE']);
    expect(granted.status).toBe(200);
    expect((granted.body as { snapshot: MachineSnapshot }).snapshot.grants).toEqual([
      { scope: CUSTOM_SERVICE, account: '', permissions: ['any'] },
    ]);
  });

  it.each<{ name: string; type: string; payload: unknown; body: Record<string, unknown>; status: number; code: string }>([
    {
      name: 'a grant of a service request with no grant to write',
      type: 'predefined',
      payload: { scope: 'slack-api', permissions: ['any'] },
      body: { verdict: 'GRANTED' },
      status: 400,
      code: 'BAD_REQUEST',
    },
    {
      name: 'a grant for another scope than the request’s',
      type: 'predefined',
      payload: { scope: 'slack-api', permissions: ['any'] },
      body: { verdict: 'GRANTED', grant: { scope: 'github-rest-api', account: ACCOUNT, permissions: ['any'] } },
      status: 400,
      code: 'BAD_REQUEST',
    },
    {
      name: 'a grant for another service than the one a custom-service request names',
      type: 'custom-service',
      payload: { domain: 'api.example.com', scheme: 'https' },
      body: { verdict: 'GRANTED', grant: { scope: 'slack-api', account: ACCOUNT, permissions: ['any'] } },
      status: 400,
      code: 'BAD_REQUEST',
    },
    {
      name: 'a grant for an account that is not stored',
      type: 'predefined',
      payload: { scope: 'slack-api', permissions: ['any'] },
      body: { verdict: 'GRANTED', grant: { scope: 'slack-api', account: 'bob@example.com', permissions: ['any'] } },
      status: 409,
      code: 'ACCOUNT_NOT_STORED',
    },
    {
      name: 'a grant that puts no computer first on the route',
      type: 'predefined',
      payload: { scope: 'slack-api', permissions: ['any'] },
      body: {
        verdict: 'GRANTED',
        grant: { scope: 'slack-api', account: ACCOUNT, permissions: ['any'], proxy_device_id: 'not a device' },
      },
      status: 422,
      code: 'INVALID_ROUTE',
    },
    {
      name: 'a grant to write with a denial',
      type: 'predefined',
      payload: { scope: 'slack-api', permissions: ['any'] },
      body: { verdict: 'DENIED', grant: { scope: 'slack-api', account: ACCOUNT, permissions: ['any'] } },
      status: 400,
      code: 'BAD_REQUEST',
    },
    {
      name: 'a grant to write for a request for a computer’s feature',
      type: 'file-sharing',
      payload: { path: '/home/me/notes', access: 'READ' },
      body: { verdict: 'GRANTED', grant: { scope: 'slack-api', account: ACCOUNT, permissions: ['any'] } },
      status: 400,
      code: 'BAD_REQUEST',
    },
    {
      name: 'a verdict that is none',
      type: 'accounts',
      payload: {},
      body: { verdict: 'MAYBE' },
      status: 400,
      code: 'BAD_REQUEST',
    },
    {
      name: 'a member the operation does not take',
      type: 'accounts',
      payload: {},
      body: { verdict: 'DENIED', notice: 'Denied.' },
      status: 400,
      code: 'BAD_REQUEST',
    },
  ])('refuses $name, and leaves the request pending and the policy as it was', async ({ type, payload, body, status, code }) => {
    const machine = await startServingMachine();
    await storeAccount(machine, 'slack', ACCOUNT);
    const record = await machine.file(type, payload);
    const policyBefore = readFileSync(machine.policyPath, 'utf-8');

    const answer = await machine.operate('requests/resolve', { request_id: record.request_id, ...body });

    expect([answer.status, codeOf(answer)]).toEqual([status, code]);
    expect((await listRequests(machine)).pending.map((request) => request.request_id)).toEqual([record.request_id]);
    expect(existsSync(verdictPathOf(machine, record.request_id))).toBe(false);
    expect(readFileSync(machine.policyPath, 'utf-8')).toBe(policyBefore);
    expect(readMachineRulesText(machine)).toBe('{}\n');
  });

  it('records the verdict alone for a granted request for a computer’s feature', async () => {
    const machine = await startServingMachine();
    const record = await machine.file('remote-execution', {});
    const policyBefore = readFileSync(machine.policyPath, 'utf-8');

    const answer = await machine.operate('requests/resolve', { request_id: record.request_id, verdict: 'GRANTED' });

    expect(answer.status).toBe(200);
    expect((answer.body as { verdict: string }).verdict).toBe('GRANTED');
    expect(readFileSync(machine.policyPath, 'utf-8')).toBe(policyBefore);
    expect((answer.body as { snapshot: MachineSnapshot }).snapshot.own_permissions).toEqual([]);
  });

  it.each([
    ['a request the machine never kept', 'no-such-request', 404, 'UNKNOWN_REQUEST'],
    ['an id that is none', '../../permissions', 400, 'BAD_REQUEST'],
  ])('refuses %s', async (_name, requestId, status, code) => {
    const machine = await startServingMachine();

    const answer = await machine.operate('requests/resolve', { request_id: requestId, verdict: 'DENIED' });

    expect([answer.status, codeOf(answer)]).toEqual([status, code]);
  });

  it('refuses a request an agent withdrew', async () => {
    const machine = await startServingMachine();
    const record = await machine.file('accounts', {});
    await machine.asAgent('DELETE', `/permission-requests/${record.request_id}`);

    const answer = await machine.operate('requests/resolve', { request_id: record.request_id, verdict: 'GRANTED' });

    expect([answer.status, codeOf(answer)]).toEqual([404, 'UNKNOWN_REQUEST']);
  });

  it('finishes a resolve that was stopped after its verdict, and lists no such request as pending', async () => {
    const machine = await startServingMachine();
    const record = await machine.file('accounts', {});
    const pendingText = readFileSync(pendingPathOf(machine, record.request_id), 'utf-8');
    await machine.operate('requests/resolve', { request_id: record.request_id, verdict: 'DENIED' });
    // The state a resolve leaves when it stops between writing the verdict and removing the pending request.
    writeFileSync(pendingPathOf(machine, record.request_id), pendingText, { mode: 0o600 });

    const listed = await listRequests(machine);
    const again = await machine.operate('requests/resolve', { request_id: record.request_id, verdict: 'DENIED' });

    expect(listed.pending).toEqual([]);
    expect(again.status).toBe(200);
    expect(existsSync(pendingPathOf(machine, record.request_id))).toBe(false);
  });

  it('removes the verdicts that are older than one is kept, when a request is resolved and when it starts', async () => {
    const verdictGiven = (daysAgo: number, latchkeyDirectory: string): string =>
      JSON.stringify({
        request_id: `given-${String(daysAgo)}-days-ago`,
        agent_id: AGENT_ID,
        kind: 'accounts',
        verdict: 'DENIED',
        resolved_at: new Date(Date.now() - daysAgo * MILLISECONDS_PER_DAY).toISOString(),
        target: join(latchkeyDirectory, 'permissions.json'),
      });
    const machine = await startServingMachine({
      prepare: (layout) => {
        for (const daysAgo of [31, 29]) {
          writeMachineFile(
            layout,
            `permission_requests/resolved/v1/given-${String(daysAgo)}-days-ago.json`,
            verdictGiven(daysAgo, layout.latchkeyDirectory)
          );
        }
      },
    });
    const resolvedDirectory = join(machine.layout.latchkeyDirectory, 'permission_requests', 'resolved', 'v1');
    const afterStart = readdirSync(resolvedDirectory).sort();
    writeFileSync(
      join(resolvedDirectory, 'given-40-days-ago.json'),
      verdictGiven(40, machine.layout.latchkeyDirectory)
    );
    const record = await machine.file('accounts', {});
    await machine.operate('requests/resolve', { request_id: record.request_id, verdict: 'DENIED' });

    expect(afterStart).toEqual(['given-29-days-ago.json']);
    expect(readdirSync(resolvedDirectory).sort()).toEqual(
      ['given-29-days-ago.json', `${record.request_id}.json`].sort()
    );
  });
});

describe('telling the desktops that a machine’s requests changed', () => {
  it('tells each desktop when a request is filed, resolved and withdrawn, with what that desktop announced', async () => {
    const machine = await startServingMachine();
    const desktop = await startStandInDesktop();
    const otherDesktop = await startStandInDesktop();
    await announceDesktop(machine, desktop);
    await announceDesktop(machine, otherDesktop, 'host-77aa');

    const resolved = await machine.file('accounts', {});
    await desktop.waitForRequests(1);
    await machine.operate('requests/resolve', { request_id: resolved.request_id, verdict: 'DENIED' });
    await desktop.waitForRequests(2);
    const withdrawn = await machine.file('accounts', {});
    await desktop.waitForRequests(3);
    await machine.asAgent('DELETE', `/permission-requests/${withdrawn.request_id}`);
    await desktop.waitForRequests(4);
    await otherDesktop.waitForRequests(4);

    const word = {
      method: 'POST',
      target: '/permission-requests/changed',
      password: 'desktop-password-40172',
      token: 'desktop-token-66310',
      body: '',
    };
    expect(desktop.received).toEqual([word, word, word, word]);
    expect(otherDesktop.received).toEqual([word, word, word, word]);
  });

  it('gives a request its verdict, and tells the desktops, when the verdicts it no longer keeps cannot all be removed', async () => {
    const machine = await startServingMachine();
    const desktop = await startStandInDesktop();
    await announceDesktop(machine, desktop);
    const record = await machine.file('accounts', {});
    await desktop.waitForRequests(1);
    // A kept verdict whose pending request cannot be removed: a directory is where its file would be.
    writeMachineFile(
      machine.layout,
      'permission_requests/resolved/v1/an-older-request.json',
      JSON.stringify({
        request_id: 'an-older-request',
        agent_id: AGENT_ID,
        kind: 'accounts',
        verdict: 'DENIED',
        resolved_at: new Date().toISOString(),
        target: machine.policyPath,
      })
    );
    mkdirSync(pendingPathOf(machine, 'an-older-request'));

    const resolved = await machine.operate('requests/resolve', { request_id: record.request_id, verdict: 'DENIED' });

    expect(resolved.status).toBe(200);
    expect(resolved.body).toMatchObject({ verdict: 'DENIED' });
    await desktop.waitForRequests(2);
    expect(existsSync(verdictPathOf(machine, record.request_id))).toBe(true);
    expect(existsSync(pendingPathOf(machine, record.request_id))).toBe(false);
    expect(machine.logger.lines).toContainEqual(
      expect.stringMatching(/^ERROR The verdicts this machine no longer keeps were not all removed: /)
    );
  });

  it('tells no desktop of a resolve that changed nothing, nor of a request that was refused', async () => {
    const machine = await startServingMachine();
    const desktop = await startStandInDesktop();
    await announceDesktop(machine, desktop);
    const record = await machine.file('accounts', {});
    await machine.operate('requests/resolve', { request_id: record.request_id, verdict: 'DENIED' });
    await desktop.waitForRequests(2);

    await machine.operate('requests/resolve', { request_id: record.request_id, verdict: 'DENIED' });
    await machine.operate('requests/resolve', { request_id: record.request_id, verdict: 'GRANTED' });
    await machine.asAgent('POST', '/permission-requests', { agent_id: 'not-an-agent', rationale: 'r', type: 'accounts', payload: {} });
    // A request that is told of, which arrives after whatever the three above would have sent.
    await machine.file('accounts', {});
    await desktop.waitForRequests(3);

    expect(desktop.received).toHaveLength(3);
  });

  it('answers the agent at once when a desktop gives no answer, and when one cannot be reached', async () => {
    const machine = await startServingMachine();
    const silentDesktop = await startStandInDesktop({ isAnswering: false });
    await announceDesktop(machine, silentDesktop);
    mkdirSync(machine.layout.configuration.devicesDirectory, { recursive: true });
    writeFileSync(
      join(machine.layout.configuration.devicesDirectory, 'host-gone.json'),
      JSON.stringify({
        device_id: 'host-gone',
        hostname: 'gone.local',
        port: 1,
        gateway_password: 'p',
        permissions_override: 't',
      })
    );
    writeFileSync(join(machine.layout.configuration.devicesDirectory, 'host-odd.json'), '{ not a record');
    // A port no connection can be opened to, and a password no header can carry: each fails as it is sent.
    for (const [deviceId, port, password] of [
      ['host-far', 70_000, 'p'],
      ['host-bad', 1, 'line\nbreak'],
    ] as const) {
      writeFileSync(
        join(machine.layout.configuration.devicesDirectory, `${deviceId}.json`),
        JSON.stringify({
          device_id: deviceId,
          hostname: 'h.local',
          port,
          gateway_password: password,
          permissions_override: 't',
        })
      );
    }

    // The deadline a desktop is given to answer never passes, so an answer here waited for no desktop.
    // Only that wait is faked: every request is a real one.
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const record = await machine.file('accounts', {});
      const resolved = await machine.operate('requests/resolve', { request_id: record.request_id, verdict: 'DENIED' });

      expect(resolved.status).toBe(200);
      await silentDesktop.waitForRequests(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('ends the signal to a desktop that gives no answer within the deadline, and says so', async () => {
    // The server answers nothing and ends no connection itself, so one that closes was closed from the far end.
    const server = closeAfterTest(http.createServer());
    const closedByTheSignal = new Promise<void>((resolve) => {
      server.once('connection', (socket) => {
        socket.once('close', () => {
          resolve();
        });
      });
    });
    const port = await listenOnLoopback(server);
    const devicesDirectory = makeTemporaryDirectory();
    writeFileSync(
      join(devicesDirectory, 'host-silent.json'),
      JSON.stringify({
        device_id: 'host-silent',
        hostname: 'silent.local',
        port,
        gateway_password: 'p',
        permissions_override: 't',
      })
    );
    const logger = createRecordingLogger();
    const signal = new DesktopSignal(devicesDirectory, logger, 50);

    signal.tellDesktops();
    await closedByTheSignal;

    expect(logger.lines).toEqual([
      'INFO The desktop host-silent was not told that requests changed: no answer within 50 milliseconds',
    ]);
  });
});
