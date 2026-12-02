import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

import { generateKey } from 'latchkey';
import { describe, expect, it } from 'vitest';

import { machinePolicyLocation } from '../src/operations/policyLocation.js';
import type { MachineSnapshot, RequestsAnswer } from '../src/operations/types.js';
import { buildAccountGrant } from '../src/policy/accountScopes.js';
import {
  agentBaselinePolicy,
  FORWARDED_ROUTES_PERMISSION,
  MACHINE_UPDATE_PERMISSION,
  withMachineBaseline,
} from '../src/policy/baseline.js';
import { addToGrantsBeforeSplit, mergeFragments, splitDeviceGrants } from '../src/policy/grantsSplit.js';
import type { JsonObject } from '../src/policy/json.js';
import { machineSeedPolicy, prepareMachinePolicy } from '../src/policy/machinePolicy.js';
import type { PolicyLocation } from '../src/policy/policyFile.js';
import {
  createRecordingLogger,
  makeMachineLayout,
  makeTemporaryDirectory,
  sendOperation,
  startMachine,
  writeMachineFile,
  type MachineLayout,
} from './support.js';

const AGENT_IDS = ['agent-11111111111111111111111111111111', 'agent-22222222222222222222222222222222'];
const DEVICE_ID = 'host-3f9c';
const CUSTOM_SERVICE = 'custom_https_api_example_com';
const AGENT_LIST_SCOPE = 'minds-api-proxy-per-agent-unauthorized';
const BASELINE_SELF_PERMISSIONS = [
  'latchkey-self-create-permission-request',
  'latchkey-self-delete-permission-request',
  'latchkey-self-read-self-permissions',
  'latchkey-self-read-available-permissions',
  'latchkey-self-read-devices',
  'minds-api-proxy-per-agent',
  'minds-api-schema-read',
  'minds-app-version-read',
  'minds-api-timezone-read',
];
const OWN_PERMISSIONS = [
  `minds-file-server-read-${DEVICE_ID}:/home/me/notes`,
  `remote-execution-${DEVICE_ID}`,
  'minds-workspaces-read',
  'minds-accounts-read',
];
const ONLY_DEFINED_PERMISSION = 'minds-file-server-write-host-77aa:/home/me/projects';
const CUSTOM_SCOPE_SCHEMA: JsonObject = {
  properties: { domain: { const: 'api.example.com' }, protocol: { const: 'https' } },
  required: ['domain', 'protocol'],
};

function egressKey(scope: string): string {
  return `desktop-egress:${DEVICE_ID}:${scope}`;
}

function egressSchema(scope: string): JsonObject {
  return {
    allOf: [
      { $ref: `#/$defs/${scope}` },
      {
        properties: {
          customMetadata: {
            type: 'object',
            properties: { deviceId: { const: DEVICE_ID }, account: { type: 'null' } },
            required: ['deviceId'],
          },
        },
        required: ['customMetadata'],
      },
    ],
  };
}

function agentListSchema(agentIds: readonly string[]): JsonObject {
  return {
    properties: {
      domain: { const: 'latchkey-self.invalid' },
      path: {
        type: 'string',
        pattern: '^/minds-api-proxy/api/v1/agents/[^/]+(/.*)?$',
        not: { anyOf: agentIds.map((agentId) => ({ pattern: `^/minds-api-proxy/api/v1/agents/${agentId}/(.*)$` })) },
      },
    },
    required: ['domain', 'path'],
  };
}

function ownSchema(name: string): JsonObject {
  return { properties: { path: { const: `/minds-api-proxy/of/${name}` } }, required: ['path'] };
}

const SLACK_GRANT = buildAccountGrant('slack-api', 'alice@example.com', ['slack-read-all'], null);
const CUSTOM_GRANT = buildAccountGrant(CUSTOM_SERVICE, '', ['any'], CUSTOM_SCOPE_SCHEMA);

/**
 * A policy as a machine holds one from before the split, after a while in
 * use: the baseline with two agents listed, a shared path, commands, the
 * Studio API and the accounts granted on one computer, a shared path that
 * was turned off again, two services sent out through that computer, and
 * grants for two third-party services.
 */
function policyFromBeforeTheSplit(): JsonObject {
  const baseline = agentBaselinePolicy();
  const rules = (baseline['rules'] as JsonObject[]).map((rule) =>
    'latchkey-self' in rule ? { 'latchkey-self': [...BASELINE_SELF_PERMISSIONS, ...OWN_PERMISSIONS] } : rule
  );
  return {
    rules: [
      ...rules,
      { [SLACK_GRANT.ruleKey]: SLACK_GRANT.permissions },
      { [egressKey('slack-api')]: ['any'] },
      { [CUSTOM_GRANT.ruleKey]: CUSTOM_GRANT.permissions },
      { [egressKey(CUSTOM_SERVICE)]: ['any'] },
    ],
    schemas: {
      ...(baseline['schemas'] as JsonObject),
      [AGENT_LIST_SCOPE]: agentListSchema(AGENT_IDS),
      ...Object.fromEntries([...OWN_PERMISSIONS, ONLY_DEFINED_PERMISSION].map((name) => [name, ownSchema(name)])),
      ...SLACK_GRANT.schemas,
      ...CUSTOM_GRANT.schemas,
      [egressKey('slack-api')]: egressSchema('slack-api'),
      [egressKey(CUSTOM_SERVICE)]: egressSchema(CUSTOM_SERVICE),
    },
  };
}

/** What is left of that policy on the machine, and what left it for the computers. */
function expectedAfterTheSplit(): { readonly policy: JsonObject; readonly moved: JsonObject } {
  const seed = machineSeedPolicy();
  return {
    policy: {
      rules: [
        ...(seed['rules'] as JsonObject[]),
        { [SLACK_GRANT.ruleKey]: SLACK_GRANT.permissions },
        { [CUSTOM_GRANT.ruleKey]: CUSTOM_GRANT.permissions },
      ],
      schemas: { ...(seed['schemas'] as JsonObject), ...SLACK_GRANT.schemas, ...CUSTOM_GRANT.schemas },
    },
    moved: {
      rules: [
        { [AGENT_LIST_SCOPE]: [] },
        { 'latchkey-self': OWN_PERMISSIONS },
        { [egressKey('slack-api')]: ['any'] },
        { [egressKey(CUSTOM_SERVICE)]: ['any'] },
      ],
      schemas: {
        [AGENT_LIST_SCOPE]: agentListSchema(AGENT_IDS),
        ...Object.fromEntries([...OWN_PERMISSIONS, ONLY_DEFINED_PERMISSION].map((name) => [name, ownSchema(name)])),
        [egressKey('slack-api')]: egressSchema('slack-api'),
        [egressKey(CUSTOM_SERVICE)]: egressSchema(CUSTOM_SERVICE),
        // The scope a moved rule refers to goes with it, and stays for the grant that is left.
        [CUSTOM_SERVICE]: CUSTOM_SCOPE_SCHEMA,
      },
    },
  };
}

function makeLocation(): PolicyLocation {
  const directory = join(makeTemporaryDirectory(), 'latchkey');
  mkdirSync(directory, { mode: 0o700 });
  return machinePolicyLocation(directory);
}

function readJson(path: string): JsonObject {
  return JSON.parse(readFileSync(path, 'utf-8')) as JsonObject;
}

function splitFileOf(location: PolicyLocation): string {
  if (location.grantsBeforeSplitPath === null) {
    throw new Error('The location keeps no file of what was split from its policy.');
  }
  return location.grantsBeforeSplitPath;
}

describe('the policy a machine starts from', () => {
  it('is the baseline without the list of agents, with the permissions for the forwarded routes and for the update of its doorway', () => {
    const seed = machineSeedPolicy();

    expect(seed['rules']).toEqual([
      { 'minds-api-proxy-report': ['minds-api-proxy-report-allow'] },
      { 'latchkey-self': [...BASELINE_SELF_PERMISSIONS, FORWARDED_ROUTES_PERMISSION, MACHINE_UPDATE_PERMISSION] },
    ]);
    const schemas = seed['schemas'] as JsonObject;
    expect(schemas).not.toHaveProperty(AGENT_LIST_SCOPE);
    expect(schemas[FORWARDED_ROUTES_PERMISSION]).toEqual({
      properties: { path: { type: 'string', pattern: '^/minds-api-proxy(/|$)' } },
      required: ['path'],
    });
    expect(schemas[MACHINE_UPDATE_PERMISSION]).toEqual({
      properties: { path: { const: '/machine/update' } },
      required: ['path'],
    });
    // Every name a rule lists is defined, and so are the additional services' scopes.
    for (const name of ['latchkey-self', 'minds-api-proxy-report', ...BASELINE_SELF_PERMISSIONS, 'claude-ai', 'everything']) {
      expect(schemas, name).toHaveProperty([name]);
    }
  });

  it('holds nothing that is a computer’s to keep, so the split takes nothing out of it', () => {
    const seed = machineSeedPolicy();

    const split = splitDeviceGrants(seed);

    expect(split.moved).toEqual({ rules: [], schemas: {} });
    expect(split.policy).toEqual(seed);
  });
});

describe('bringing a policy up to this build’s baseline', () => {
  it('adds the permissions the rule for the gateway’s own routes lacks, and takes nothing away', () => {
    const policy: JsonObject = {
      include: ['elsewhere.json'],
      rules: [{ 'latchkey-self': ['latchkey-self-read-devices', 'a-permission-of-its-own'] }, { 'slack-api:': ['any'] }],
      schemas: { 'a-permission-of-its-own': {}, 'claude-ai': { stale: true } },
    };

    const updated = withMachineBaseline(policy);

    expect(updated['include']).toEqual(['elsewhere.json']);
    expect(updated['rules']).toEqual([
      {
        'latchkey-self': [
          'latchkey-self-read-devices',
          'a-permission-of-its-own',
          ...BASELINE_SELF_PERMISSIONS.filter((name) => name !== 'latchkey-self-read-devices'),
          FORWARDED_ROUTES_PERMISSION,
          MACHINE_UPDATE_PERMISSION,
        ],
      },
      { 'slack-api:': ['any'] },
    ]);
    const schemas = updated['schemas'] as JsonObject;
    expect(schemas['a-permission-of-its-own']).toEqual({});
    expect(schemas['claude-ai']).toEqual((machineSeedPolicy()['schemas'] as JsonObject)['claude-ai']);
    expect(schemas).toHaveProperty(['minds-api-schema-read']);
    // A permission the rule already listed keeps whatever defines it.
    expect(schemas).not.toHaveProperty(['latchkey-self-read-devices']);
  });

  it('makes up no rule for a policy that has none for the gateway’s own routes', () => {
    const updated = withMachineBaseline({ rules: [{ any: ['any'] }] });

    expect(updated['rules']).toEqual([{ any: ['any'] }]);
  });

  it('changes nothing in a policy that is up to date', () => {
    expect(withMachineBaseline(machineSeedPolicy())).toEqual(machineSeedPolicy());
  });
});

describe('taking what is a computer’s own out of a policy', () => {
  it('moves the grants for the computers, the rules that send requests out and the list of agents', () => {
    const split = splitDeviceGrants(policyFromBeforeTheSplit());

    expect(withMachineBaseline(split.policy)).toEqual(expectedAfterTheSplit().policy);
    expect({ rules: split.moved.rules, schemas: split.moved.schemas }).toEqual(expectedAfterTheSplit().moved);
  });

  it('moves nothing out of a policy that holds grants for third-party services alone', () => {
    const policy = expectedAfterTheSplit().policy;

    const split = splitDeviceGrants(policy);

    expect(split.policy).toBe(policy);
    expect(split.moved).toEqual({ rules: [], schemas: {} });
  });

  it('merges what two splits moved without losing or repeating any of it', () => {
    const merged = mergeFragments(
      { rules: [{ 'latchkey-self': ['a', 'b'] }, { 'desktop-egress:host-1:slack-api': ['any'] }], schemas: { a: {}, b: {} } },
      { rules: [{ 'latchkey-self': ['b', 'c'] }], schemas: { b: { later: true }, c: {} } }
    );

    expect(merged).toEqual({
      rules: [{ 'latchkey-self': ['a', 'b', 'c'] }, { 'desktop-egress:host-1:slack-api': ['any'] }],
      schemas: { a: {}, b: { later: true }, c: {} },
    });
  });
});

describe('preparing the policy file of a machine', () => {
  it('seeds a machine that has no policy, or one with no rule, and leaves the stamp to be written', () => {
    const withNone = makeLocation();
    const withNoRule = makeLocation();
    writeFileSync(withNoRule.permissionsPath, '{"rules":[]}');

    const states = [withNone, withNoRule].map((location) => prepareMachinePolicy(location, createRecordingLogger()));

    expect(states).toEqual(['STAMP_DUE', 'STAMP_DUE']);
    for (const location of [withNone, withNoRule]) {
      expect(readJson(location.permissionsPath)).toEqual(machineSeedPolicy());
      expect(statSync(location.permissionsPath).mode & 0o777).toBe(0o600);
      expect(existsSync(location.formatVersionPath)).toBe(false);
      expect(existsSync(splitFileOf(location))).toBe(false);
    }
  });

  it.each([['1\n'], ['0\n'], [null]])('splits a policy stamped %j, into the file beside it', (stamp) => {
    const location = makeLocation();
    writeFileSync(location.permissionsPath, JSON.stringify(policyFromBeforeTheSplit()));
    if (stamp !== null) {
      writeFileSync(location.formatVersionPath, stamp);
    }

    const state = prepareMachinePolicy(location, createRecordingLogger());

    expect(state).toBe('STAMP_DUE');
    expect(readJson(location.permissionsPath)).toEqual(expectedAfterTheSplit().policy);
    expect(readJson(splitFileOf(location))).toEqual(expectedAfterTheSplit().moved);
    expect(statSync(splitFileOf(location)).mode & 0o777).toBe(0o600);
    // The stamp is written last, by whoever finished everything the format stands for.
    expect(existsSync(location.formatVersionPath) ? readFileSync(location.formatVersionPath, 'utf-8') : null).toBe(stamp);
  });

  it('comes to the same files when it is run again after stopping between the two', () => {
    const location = makeLocation();
    writeFileSync(location.permissionsPath, JSON.stringify(policyFromBeforeTheSplit()));
    writeFileSync(location.formatVersionPath, '1\n');
    // Where a split stops after writing what it moved and before writing the policy without it.
    addToGrantsBeforeSplit(splitFileOf(location), splitDeviceGrants(policyFromBeforeTheSplit()).moved);
    expect(readJson(location.permissionsPath)).toEqual(policyFromBeforeTheSplit());

    prepareMachinePolicy(location, createRecordingLogger());

    expect(readJson(location.permissionsPath)).toEqual(expectedAfterTheSplit().policy);
    expect(readJson(splitFileOf(location))).toEqual(expectedAfterTheSplit().moved);
  });

  it('writes nothing when it is run again once it is done', () => {
    const location = makeLocation();
    writeFileSync(location.permissionsPath, JSON.stringify(policyFromBeforeTheSplit()));
    prepareMachinePolicy(location, createRecordingLogger());
    const longAgo = new Date('2020-01-01T00:00:00Z');
    utimesSync(location.permissionsPath, longAgo, longAgo);
    utimesSync(splitFileOf(location), longAgo, longAgo);

    const unstamped = prepareMachinePolicy(location, createRecordingLogger());
    writeFileSync(location.formatVersionPath, '2\n');
    const stamped = prepareMachinePolicy(location, createRecordingLogger());

    expect([unstamped, stamped]).toEqual(['STAMP_DUE', 'CURRENT']);
    expect(statSync(location.permissionsPath).mtime).toEqual(longAgo);
    expect(statSync(splitFileOf(location)).mtime).toEqual(longAgo);
  });

  it('adds what a newer baseline has to a policy in this build’s format, and splits nothing from it', () => {
    const location = makeLocation();
    const held = expectedAfterTheSplit().policy;
    const rules = (held['rules'] as JsonObject[]).map((rule) =>
      'latchkey-self' in rule ? { 'latchkey-self': ['latchkey-self-read-devices', 'remote-execution-host-3f9c'] } : rule
    );
    writeFileSync(location.permissionsPath, JSON.stringify({ ...held, rules }));
    writeFileSync(location.formatVersionPath, '2\n');

    const state = prepareMachinePolicy(location, createRecordingLogger());

    expect(state).toBe('CURRENT');
    const selfRule = (readJson(location.permissionsPath)['rules'] as JsonObject[]).find((rule) => 'latchkey-self' in rule);
    expect(selfRule?.['latchkey-self']).toEqual([
      'latchkey-self-read-devices',
      'remote-execution-host-3f9c',
      ...BASELINE_SELF_PERMISSIONS.filter((name) => name !== 'latchkey-self-read-devices'),
      FORWARDED_ROUTES_PERMISSION,
      MACHINE_UPDATE_PERMISSION,
    ]);
    expect(existsSync(splitFileOf(location))).toBe(false);
  });

  it('leaves a policy a newer build wrote as it is', () => {
    const location = makeLocation();
    const text = JSON.stringify(policyFromBeforeTheSplit());
    writeFileSync(location.permissionsPath, text);
    writeFileSync(location.formatVersionPath, '3\n');
    const logger = createRecordingLogger();

    const state = prepareMachinePolicy(location, logger);

    expect(state).toBe('NEWER');
    expect(readFileSync(location.permissionsPath, 'utf-8')).toBe(text);
    expect(existsSync(splitFileOf(location))).toBe(false);
    expect(logger.lines.filter((line) => line.startsWith('WARNING'))).toHaveLength(1);
  });
});

const FILED_AT = '2026-11-20T08:15:00.000Z';

function filedCopy(requestId: string, devices: unknown, body: unknown): string {
  return `${JSON.stringify({ request_id: requestId, devices, created_at: FILED_AT, body })}\n`;
}

function writeFiledCopy(layout: MachineLayout, requestId: string, devices: unknown, body: unknown): void {
  writeMachineFile(layout, `filed_permission_requests/v1/${requestId}.json`, filedCopy(requestId, devices, body));
}

/** A machine from before the split: its policy, the rules of where requests leave from, and the requests it kept for the desktops. */
function makeMachineFromBeforeTheSplit(): MachineLayout {
  const layout = makeMachineLayout();
  writeMachineFile(layout, 'permissions.json', JSON.stringify(policyFromBeforeTheSplit()));
  writeMachineFile(layout, 'permissions-format-version', '1\n');
  writeMachineFile(layout, 'proxyRules.json', JSON.stringify({ slack: [DEVICE_ID, 'self'] }));
  writeFiledCopy(layout, 'request-for-a-service', '*', {
    agent_id: AGENT_IDS[0],
    rationale: 'To read the channel history.',
    type: 'predefined',
    payload: { scope: 'slack-api', permissions: ['slack-read-all'], account: 'alice@example.com' },
  });
  writeFiledCopy(layout, 'request-for-a-computer', [DEVICE_ID], {
    agent_id: AGENT_IDS[1],
    rationale: 'To read the notes.',
    type: 'file-sharing',
    payload: { path: '~/notes', access: 'READ' },
  });
  writeFiledCopy(layout, 'request-that-does-not-pass', '*', {
    agent_id: AGENT_IDS[0],
    rationale: 'To read a secret-looking-path.',
    type: 'file-sharing',
    payload: { path: 'relative/secret-looking-path', access: 'READ' },
  });
  writeMachineFile(layout, 'filed_permission_requests/v1/not-a-copy.json', '{ not json');
  return layout;
}

async function readSnapshot(layout: MachineLayout): Promise<MachineSnapshot> {
  const answer = await sendOperation(layout.configuration.ownerSocketPath, 'snapshot');
  expect(answer.status).toBe(200);
  return answer.body as MachineSnapshot;
}

async function readRequests(layout: MachineLayout): Promise<RequestsAnswer> {
  const answer = await sendOperation(layout.configuration.ownerSocketPath, 'requests');
  expect(answer.status).toBe(200);
  return answer.body as RequestsAnswer;
}

function readMachineText(layout: MachineLayout, name: string): string {
  return readFileSync(join(layout.latchkeyDirectory, name), 'utf-8');
}

describe('a machine whose doorway starts', () => {
  it('gives a machine that has no policy the one every host starts from, stamped', async () => {
    const layout = makeMachineLayout();

    await startMachine(layout);

    expect(JSON.parse(readMachineText(layout, 'permissions.json'))).toEqual(machineSeedPolicy());
    expect(readMachineText(layout, 'permissions-format-version')).toBe('2\n');
    expect(existsSync(join(layout.latchkeyDirectory, 'device_grants_before_split.json'))).toBe(false);
    const snapshot = await readSnapshot(layout);
    expect([snapshot.policy_format, snapshot.own_permissions, snapshot.grants_before_split]).toEqual(['CURRENT', [], null]);
  });

  it('brings a machine from before the split to this build: its policy, what left it, and its requests', async () => {
    const layout = makeMachineFromBeforeTheSplit();
    const logger = createRecordingLogger();

    await startMachine(layout, logger);

    expect(JSON.parse(readMachineText(layout, 'permissions.json'))).toEqual(expectedAfterTheSplit().policy);
    expect(readMachineText(layout, 'permissions-format-version')).toBe('2\n');
    const snapshot = await readSnapshot(layout);
    expect(snapshot.policy_format).toBe('CURRENT');
    expect(snapshot.own_permissions).toEqual([]);
    expect(snapshot.grants_before_split).toEqual(expectedAfterTheSplit().moved);
    expect(snapshot.grants).toEqual([
      { scope: 'slack-api', account: 'alice@example.com', permissions: ['slack-read-all'] },
      { scope: CUSTOM_SERVICE, account: '', permissions: ['any'] },
    ]);
    expect(snapshot.routes).toEqual([{ service: 'slack', route: [DEVICE_ID, 'self'] }]);
    const policyPath = join(layout.latchkeyDirectory, 'permissions.json');
    expect((await readRequests(layout)).pending).toEqual([
      {
        request_id: 'request-for-a-computer',
        agent_id: AGENT_IDS[1],
        kind: 'file-sharing',
        payload: { path: '~/notes', access: 'READ' },
        rationale: 'To read the notes.',
        created_at: FILED_AT,
        devices: [DEVICE_ID],
      },
      {
        request_id: 'request-for-a-service',
        agent_id: AGENT_IDS[0],
        kind: 'predefined',
        payload: { scope: 'slack-api', permissions: ['slack-read-all'], account: 'alice@example.com' },
        rationale: 'To read the channel history.',
        created_at: FILED_AT,
        devices: null,
      },
    ]);
    const kept = JSON.parse(readMachineText(layout, 'permission_requests/v3/request-for-a-service.json')) as JsonObject;
    expect(kept['target']).toBe(policyPath);
    expect(Object.keys(kept['effect'] as JsonObject).sort()).toEqual(['rules', 'schemas']);
    expect(readdirSync(join(layout.latchkeyDirectory, 'filed_permission_requests', 'v1'))).toEqual([]);
    const dropped = logger.lines.filter((line) => line.includes('Dropped'));
    expect(dropped).toHaveLength(2);
    expect(dropped.join('\n')).toContain('request-that-does-not-pass');
    // What an agent asked for is no business of a log.
    expect(logger.lines.join('\n')).not.toContain('secret-looking-path');
  });

  it('answers a route from before routes from the grants that left the policy', async () => {
    const layout = makeMachineFromBeforeTheSplit();
    writeMachineFile(layout, 'proxyRules.json', '{"slack":true,"github":true}');

    await startMachine(layout);

    expect((await readSnapshot(layout)).routes).toEqual([{ service: 'slack', route: [DEVICE_ID] }]);
  });

  it('finishes what an earlier start left undone, and does none of it twice', async () => {
    const layout = makeMachineFromBeforeTheSplit();
    const first = await startMachine(layout);
    await first.stop();
    const policyAfterFirst = readMachineText(layout, 'permissions.json');
    const movedAfterFirst = readMachineText(layout, 'device_grants_before_split.json');
    // Where a start stops before it wrote the stamp, with one copy not yet turned into a request.
    rmSync(join(layout.latchkeyDirectory, 'permissions-format-version'));
    rmSync(join(layout.latchkeyDirectory, 'permission_requests', 'v3', 'request-for-a-computer.json'));
    writeFiledCopy(layout, 'request-for-a-computer', [DEVICE_ID], {
      agent_id: AGENT_IDS[1],
      rationale: 'To read the notes.',
      type: 'file-sharing',
      payload: { path: '~/notes', access: 'READ' },
    });
    // One that was turned already, whose copy the stop left behind.
    writeFiledCopy(layout, 'request-for-a-service', '*', { agent_id: 'no longer what was filed' });

    await startMachine(layout);

    expect(readMachineText(layout, 'permissions-format-version')).toBe('2\n');
    expect(readMachineText(layout, 'permissions.json')).toBe(policyAfterFirst);
    expect(readMachineText(layout, 'device_grants_before_split.json')).toBe(movedAfterFirst);
    const pending = (await readRequests(layout)).pending;
    expect(pending.map((request) => [request.request_id, request.agent_id])).toEqual([
      ['request-for-a-computer', AGENT_IDS[1]],
      ['request-for-a-service', AGENT_IDS[0]],
    ]);
    expect(readdirSync(join(layout.latchkeyDirectory, 'filed_permission_requests', 'v1'))).toEqual([]);
  });

  it('leaves a request that was answered answered when a copy of it turns up once its policy is stamped', async () => {
    const layout = makeMachineFromBeforeTheSplit();
    const first = await startMachine(layout);
    const denied = await sendOperation(layout.configuration.ownerSocketPath, 'requests/resolve', {
      request_id: 'request-for-a-computer',
      verdict: 'DENIED',
    });
    expect(denied.status).toBe(200);
    await first.stop();
    writeFiledCopy(layout, 'request-for-a-computer', '*', {
      agent_id: AGENT_IDS[1],
      rationale: 'To read the notes.',
      type: 'file-sharing',
      payload: { path: '~/notes', access: 'READ' },
    });

    await startMachine(layout);

    const requests = await readRequests(layout);
    expect(requests.pending.map((request) => request.request_id)).toEqual(['request-for-a-service']);
    expect(requests.resolved.map((verdict) => [verdict.request_id, verdict.verdict])).toEqual([
      ['request-for-a-computer', 'DENIED'],
    ]);
    expect(readdirSync(join(layout.latchkeyDirectory, 'filed_permission_requests', 'v1'))).toEqual([]);
  });

  it('stamps its policy and keeps a copy it cannot check, which a later start turns into a request', async () => {
    const layout = makeMachineFromBeforeTheSplit();
    // A store the machine's key does not open, so that no catalog can be built to check a scope against.
    writeMachineFile(layout, 'machine_encryption_key', `${generateKey()}\n`);
    writeMachineFile(layout, 'credentials.json.enc', 'a store under some other key');
    const copiesDirectory = join(layout.latchkeyDirectory, 'filed_permission_requests', 'v1');
    const logger = createRecordingLogger();

    const first = await startMachine(layout, logger);

    expect(readMachineText(layout, 'permissions-format-version')).toBe('2\n');
    expect(JSON.parse(readMachineText(layout, 'permissions.json'))).toEqual(expectedAfterTheSplit().policy);
    expect(readdirSync(copiesDirectory)).toEqual(['request-for-a-service.json']);
    expect((await readRequests(layout)).pending.map((request) => request.request_id)).toEqual(['request-for-a-computer']);
    const left = logger.lines.filter((line) => line.includes('request-for-a-service'));
    expect(left).toHaveLength(1);
    expect(left[0]).toContain('could not be checked');
    expect(logger.lines.filter((line) => line.includes('could not be brought up to date'))).toEqual([]);

    await first.stop();
    rmSync(join(layout.latchkeyDirectory, 'credentials.json.enc'));
    await startMachine(layout);

    expect((await readSnapshot(layout)).policy_format).toBe('CURRENT');
    expect(readdirSync(copiesDirectory)).toEqual([]);
    expect((await readRequests(layout)).pending.map((request) => [request.request_id, request.kind])).toEqual([
      ['request-for-a-computer', 'file-sharing'],
      ['request-for-a-service', 'predefined'],
    ]);
  });
});
