import { existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

import { generateKey } from 'latchkey';
import { beforeEach, describe, expect, it } from 'vitest';

import { readDesktopConfiguration } from '../src/configuration.js';
import { accountScopeKey, buildAccountGrant } from '../src/policy/accountScopes.js';
import { agentBaselinePolicy } from '../src/policy/baseline.js';
import type { JsonObject } from '../src/policy/json.js';
import { DOORWAY_HOST_HEADER, OPERATION_NAMES, type MachineSnapshot } from '../src/operations/types.js';
import type { DoorwayStatus } from '../src/status.js';
import {
  DESKTOP_GATEWAY_PASSWORD,
  makeDesktopLayout,
  requestOverTcp,
  sendOperation,
  setDesktopExtensionEnvironmentForTest,
  startDesktop,
  storeBearerToken,
  type DesktopLayout,
  type OperationAnswer,
} from './support.js';

const HOST_ID = 'host-0a41c7';
const OTHER_HOST_ID = 'host-93be02';
const ACCOUNT = 'alice@example.com';

interface StartedDesktop {
  readonly layout: DesktopLayout;
  readonly agentPort: number;
  /** Send an operation about the policy of the host named, or of none when `hostId` is null. */
  operate(hostId: string | null, operationPath: string, body?: unknown): Promise<OperationAnswer>;
}

async function startOperatedDesktop(): Promise<StartedDesktop> {
  const layout = await makeDesktopLayout();
  const doorway = await startDesktop(layout.configuration);
  return {
    layout,
    agentPort: doorway.agentListenerAddress()?.port ?? 0,
    operate: (hostId, operationPath, body) =>
      sendOperation(
        layout.configuration.ownerSocketPath,
        operationPath,
        body,
        hostId === null ? undefined : { [DOORWAY_HOST_HEADER]: hostId }
      ),
  };
}

function hostDirectoryOf(desktop: StartedDesktop, hostId: string): string {
  return join(desktop.layout.configuration.hostsDirectory, hostId);
}

/** Write the policy this computer keeps for one local workspace's host, stamped as this build writes it. */
function writeHostPolicy(desktop: StartedDesktop, hostId: string, policy: JsonObject): void {
  const directory = hostDirectoryOf(desktop, hostId);
  mkdirSync(directory, { recursive: true });
  writeFileSync(join(directory, 'latchkey_permissions.json'), JSON.stringify(policy));
  writeFileSync(join(directory, 'permissions-format-version'), '1\n');
}

function readHostPolicy(desktop: StartedDesktop, hostId: string): JsonObject {
  return JSON.parse(
    readFileSync(join(hostDirectoryOf(desktop, hostId), 'latchkey_permissions.json'), 'utf-8')
  ) as JsonObject;
}

async function storeAccount(desktop: StartedDesktop, serviceName: string, account: string): Promise<void> {
  const { latchkeyDirectory, encryptionKey } = desktop.layout.configuration;
  await storeBearerToken(latchkeyDirectory, encryptionKey, serviceName, account, 'token-27751');
}

function snapshotOf(answer: OperationAnswer): MachineSnapshot {
  expect(answer.status).toBe(200);
  return (answer.body as { snapshot: MachineSnapshot }).snapshot;
}

// What a policy on the user's computer holds that a machine's does not: the gate that keeps an agent
// nobody registered away from the Studio API, with the list of the agents that were.
const PER_AGENT_GATE = 'minds-api-proxy-per-agent-unauthorized';
const DESKTOP_ONLY_POLICY: JsonObject = {
  rules: [{ [PER_AGENT_GATE]: [] }, { 'latchkey-self': ['latchkey-self-read-devices', 'minds-accounts-read'] }],
  schemas: {
    [PER_AGENT_GATE]: {
      properties: {
        path: { type: 'string', not: { anyOf: [{ pattern: '^/minds-api-proxy/api/v1/agents/agent-1(/.*)?$' }] } },
      },
    },
    'minds-accounts-read': { properties: { method: { const: 'GET' } } },
  },
};

beforeEach(() => {
  setDesktopExtensionEnvironmentForTest();
});

describe('the configuration of a computer’s doorway', () => {
  it('names the directory of the hosts’ policies, and is refused without it', () => {
    const environment = {
      LATCHKEY_DIRECTORY: '/home/me/.latchkey',
      LATCHKEY_ENCRYPTION_KEY: 'a-key',
      LATCHKEY_GATEWAY_LISTEN_PASSWORD: 'a-password',
      LATCHKEY_GATEWAY_LISTEN_HOST: '127.0.0.1',
      LATCHKEY_GATEWAY_LISTEN_PORT: '0',
      LATCHKEY_PERMISSIONS_CONFIG: '/home/me/.latchkey/default.json',
      DOORWAY_OWNER_SOCKET_PATH: '/home/me/run/owner.sock',
    };

    expect(
      readDesktopConfiguration({ ...environment, DOORWAY_HOSTS_DIRECTORY: '/home/me/.latchkey/hosts' }).hostsDirectory
    ).toBe('/home/me/.latchkey/hosts');
    expect(() => readDesktopConfiguration(environment)).toThrow('DOORWAY_HOSTS_DIRECTORY');
    expect(() => readDesktopConfiguration({ ...environment, DOORWAY_HOSTS_DIRECTORY: 'hosts' })).toThrow(
      'absolute path'
    );
  });

  it('names this computer’s device id when it was started with one', () => {
    const environment = {
      LATCHKEY_DIRECTORY: '/home/me/.latchkey',
      LATCHKEY_ENCRYPTION_KEY: 'a-key',
      LATCHKEY_GATEWAY_LISTEN_PASSWORD: 'a-password',
      LATCHKEY_GATEWAY_LISTEN_HOST: '127.0.0.1',
      LATCHKEY_GATEWAY_LISTEN_PORT: '0',
      LATCHKEY_PERMISSIONS_CONFIG: '/home/me/.latchkey/default.json',
      DOORWAY_OWNER_SOCKET_PATH: '/home/me/run/owner.sock',
      DOORWAY_HOSTS_DIRECTORY: '/home/me/.latchkey/hosts',
    };

    expect(readDesktopConfiguration(environment).localDeviceId).toBeNull();
    expect(
      readDesktopConfiguration({ ...environment, LATCHKEY_EXTENSION_LOCAL_DEVICE_ID: 'host-3f9c' }).localDeviceId
    ).toBe('host-3f9c');
  });
});

describe('the operations of a computer’s doorway', () => {
  it('are every operation but the ones over connected desktops, which it keeps no record of, the ones over a browser state, which it hands to nobody, the read of the update of a doorway, which the app ships here, and the machine group', async () => {
    const desktop = await startOperatedDesktop();

    const status = (await desktop.operate(null, 'status')).body as DoorwayStatus;
    const devices = await desktop.operate(HOST_ID, 'devices');
    const announced = await desktop.operate(HOST_ID, 'devices/announce', { device_id: 'host-3f9c' });
    const handedOut = await desktop.operate(HOST_ID, 'browser-state/export', { key: generateKey() });
    const taken = await desktop.operate(HOST_ID, 'browser-state/import', { key: generateKey(), browser_state: null });

    expect(status.operations).toEqual(
      OPERATION_NAMES.filter(
        (name) =>
          !name.startsWith('devices') &&
          !name.startsWith('browser-state.') &&
          name !== 'update' &&
          !name.startsWith('machine.')
      )
    );
    expect([handedOut.status, taken.status]).toEqual([404, 404]);
    expect(existsSync(join(desktop.layout.configuration.latchkeyDirectory, 'browser_state_choice'))).toBe(false);
    expect(status.catalog_version).toBe(
      ((await desktop.operate(HOST_ID, 'snapshot')).body as MachineSnapshot).catalog_version
    );
    expect([devices.status, announced.status]).toEqual([404, 404]);
    expect(devices.body).toEqual({ code: 'NOT_FOUND', error: expect.any(String) as string, detail: null });
  });

  it.each(['snapshot', 'catalog'])('refuse the read %s when it names no host', async (operationPath) => {
    const desktop = await startOperatedDesktop();

    const answer = await desktop.operate(null, operationPath);

    expect(answer).toEqual({
      status: 400,
      body: { code: 'BAD_REQUEST', error: expect.any(String) as string, detail: null },
    });
  });

  it('refuse a write that names no host, and write nothing', async () => {
    const desktop = await startOperatedDesktop();
    await storeAccount(desktop, 'slack', ACCOUNT);

    const answer = await desktop.operate(null, 'policy/grant', {
      scope: 'slack-api',
      account: ACCOUNT,
      permissions: ['any'],
    });

    expect([answer.status, (answer.body as { code: string }).code]).toEqual([400, 'BAD_REQUEST']);
    expect(existsSync(desktop.layout.configuration.hostsDirectory)).toBe(false);
  });

  it.each(['../escape', 'a/b', '.hidden', 'host id', '', 'h'.repeat(129)])(
    'refuse the host id %j, which is no plain name',
    async (hostId) => {
      const desktop = await startOperatedDesktop();

      const answer = await desktop.operate(hostId, 'snapshot');

      expect([answer.status, (answer.body as { code: string }).code]).toEqual([400, 'BAD_REQUEST']);
    }
  );

  it('answer for a host id of 128 characters, the longest a plain name is', async () => {
    const desktop = await startOperatedDesktop();

    const answer = await desktop.operate('h'.repeat(128), 'snapshot');

    expect(answer.status).toBe(200);
  });

  it.each([
    { name: 'the key of its machine', fileName: 'machine_encryption_key', content: 'the key of a remote machine\n' },
    { name: 'the marker of a machine this computer leaves alone, and no key', fileName: 'machine_newer', content: '' },
  ])('refuse a host that has a machine of its own, recorded by $name', async ({ fileName, content }) => {
    const desktop = await startOperatedDesktop();
    writeHostPolicy(desktop, HOST_ID, { rules: [] });
    writeFileSync(join(hostDirectoryOf(desktop, HOST_ID), fileName), content);
    await storeAccount(desktop, 'slack', ACCOUNT);

    const read = await desktop.operate(HOST_ID, 'snapshot');
    const write = await desktop.operate(HOST_ID, 'policy/grant', {
      scope: 'slack-api',
      account: ACCOUNT,
      permissions: ['any'],
    });

    for (const answer of [read, write]) {
      expect(answer).toEqual({
        status: 409,
        body: { code: 'NOT_THIS_MACHINE', error: expect.any(String) as string, detail: null },
      });
    }
    expect(readHostPolicy(desktop, HOST_ID)).toEqual({ rules: [] });
  });

  it.each(['', '\n'])('answer for a host whose key file holds %j, which records no machine', async (content) => {
    const desktop = await startOperatedDesktop();
    writeHostPolicy(desktop, HOST_ID, { rules: [] });
    writeFileSync(join(hostDirectoryOf(desktop, HOST_ID), 'machine_encryption_key'), content);
    await storeAccount(desktop, 'slack', ACCOUNT);

    const read = await desktop.operate(HOST_ID, 'snapshot');
    const write = await desktop.operate(HOST_ID, 'policy/grant', {
      scope: 'slack-api',
      account: ACCOUNT,
      permissions: ['any'],
    });

    expect([read.status, write.status]).toEqual([200, 200]);
    expect(snapshotOf(write).grants).toEqual([{ scope: 'slack-api', account: ACCOUNT, permissions: ['any'] }]);
  });

  it('answer one store for every host, and each host’s own policy', async () => {
    const desktop = await startOperatedDesktop();
    await storeAccount(desktop, 'slack', ACCOUNT);
    writeHostPolicy(desktop, HOST_ID, DESKTOP_ONLY_POLICY);

    const granted = snapshotOf(
      await desktop.operate(HOST_ID, 'policy/grant', {
        scope: 'slack-api',
        account: ACCOUNT,
        permissions: ['slack-read-all'],
      })
    );
    const other = (await desktop.operate(OTHER_HOST_ID, 'snapshot')).body as MachineSnapshot;

    const accounts = [{ service: 'slack', account: ACCOUNT, credential_type: 'rawCurl' }];
    expect(granted).toMatchObject({
      is_store_shared: true,
      policy_format: 'CURRENT',
      accounts,
      grants: [{ scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] }],
      own_permissions: [{ name: 'minds-accounts-read', is_granted: true, is_defined: true }],
    });
    expect(other).toMatchObject({ is_store_shared: true, accounts, grants: [], own_permissions: [] });
    expect(existsSync(hostDirectoryOf(desktop, OTHER_HOST_ID))).toBe(false);
  });

  it('keep everything in a policy that an operation does not itself change', async () => {
    const desktop = await startOperatedDesktop();
    await storeAccount(desktop, 'slack', ACCOUNT);
    writeHostPolicy(desktop, HOST_ID, DESKTOP_ONLY_POLICY);
    const grant = buildAccountGrant('slack-api', ACCOUNT, ['slack-chat-read'], null);

    await desktop.operate(HOST_ID, 'policy/grant', {
      scope: 'slack-api',
      account: ACCOUNT,
      permissions: ['slack-read-all'],
    });
    await desktop.operate(HOST_ID, 'policy/toggle', {
      scope: 'slack-api',
      account: ACCOUNT,
      permission: 'slack-chat-read',
      is_enabled: true,
    });
    await desktop.operate(HOST_ID, 'policy/toggle', {
      scope: 'slack-api',
      account: ACCOUNT,
      permission: 'slack-read-all',
      is_enabled: false,
    });
    const afterWrites = readHostPolicy(desktop, HOST_ID);
    await desktop.operate(HOST_ID, 'policy/revoke', { service: 'slack', account: ACCOUNT });

    expect(afterWrites).toEqual({
      rules: [...(DESKTOP_ONLY_POLICY['rules'] as JsonObject[]), { [grant.ruleKey]: ['slack-chat-read'] }],
      schemas: { ...(DESKTOP_ONLY_POLICY['schemas'] as JsonObject), ...grant.schemas },
    });
    expect(readHostPolicy(desktop, HOST_ID)).toEqual({
      rules: DESKTOP_ONLY_POLICY['rules'],
      schemas: { ...(DESKTOP_ONLY_POLICY['schemas'] as JsonObject), ...grant.schemas },
    });
  });

  it('leave a policy that holds the grants for this computer as it is, in the format the app writes', async () => {
    const desktop = await startOperatedDesktop();
    writeHostPolicy(desktop, HOST_ID, DESKTOP_ONLY_POLICY);
    const policyPath = join(hostDirectoryOf(desktop, HOST_ID), 'latchkey_permissions.json');
    const policyBefore = readFileSync(policyPath, 'utf-8');

    const routed = await desktop.operate(HOST_ID, 'policy/route', { service: 'slack', route: ['host-3f9c', 'self'] });

    const snapshot = snapshotOf(routed);
    expect(snapshot.policy_format).toBe('CURRENT');
    expect(snapshot.own_permissions).toEqual([{ name: 'minds-accounts-read', is_granted: true, is_defined: true }]);
    expect(snapshot.grants_before_split).toBeNull();
    expect(snapshot.routes).toEqual([{ service: 'slack', route: ['host-3f9c', 'self'] }]);
    expect(readFileSync(policyPath, 'utf-8')).toBe(policyBefore);
    expect(readdirSync(hostDirectoryOf(desktop, HOST_ID)).sort()).toEqual([
      'latchkey_permissions.json',
      'permissions-format-version',
      'proxyRules.json',
    ]);
    expect(readFileSync(join(hostDirectoryOf(desktop, HOST_ID), 'permissions-format-version'), 'utf-8')).toBe('1\n');
  });

  it.each([
    ['policy/grant', { scope: 'slack-api', account: ACCOUNT, permissions: ['any'] }],
    ['policy/toggle', { scope: 'slack-api', account: ACCOUNT, permission: 'any', is_enabled: true }],
  ])(
    'write the first grant of a host that has no policy file into the policy every host starts from (%s)',
    async (operationPath, body) => {
      const desktop = await startOperatedDesktop();
      await storeAccount(desktop, 'slack', ACCOUNT);
      const baseline = agentBaselinePolicy();
      const grant = buildAccountGrant('slack-api', ACCOUNT, ['any'], null);

      const snapshot = snapshotOf(await desktop.operate(HOST_ID, operationPath, body));

      expect(snapshot.policy_format).toBe('CURRENT');
      expect(snapshot.grants).toEqual([{ scope: 'slack-api', account: ACCOUNT, permissions: ['any'] }]);
      expect(readHostPolicy(desktop, HOST_ID)).toEqual({
        rules: [...(baseline['rules'] as JsonObject[]), { [grant.ruleKey]: ['any'] }],
        schemas: { ...(baseline['schemas'] as JsonObject), ...grant.schemas },
      });
      expect(readFileSync(join(hostDirectoryOf(desktop, HOST_ID), 'permissions-format-version'), 'utf-8')).toBe(
        '1\n'
      );
    }
  );

  it.each([
    ['policy/revoke', { service: 'slack', account: ACCOUNT }],
    ['policy/toggle', { scope: 'slack-api', account: ACCOUNT, permission: 'any', is_enabled: false }],
    ['credentials/clear', { service: 'slack', account: ACCOUNT }],
  ])('create no policy for a host that has none when nothing is granted (%s)', async (operationPath, body) => {
    const desktop = await startOperatedDesktop();
    await storeAccount(desktop, 'slack', ACCOUNT);

    const snapshot = snapshotOf(await desktop.operate(HOST_ID, operationPath, body));

    expect(snapshot.grants).toEqual([]);
    expect(existsSync(join(hostDirectoryOf(desktop, HOST_ID), 'latchkey_permissions.json'))).toBe(false);
  });

  it('say a policy stamped for a machine’s own is from a newer build, and write none', async () => {
    const desktop = await startOperatedDesktop();
    await storeAccount(desktop, 'slack', ACCOUNT);
    writeHostPolicy(desktop, HOST_ID, DESKTOP_ONLY_POLICY);
    writeFileSync(join(hostDirectoryOf(desktop, HOST_ID), 'permissions-format-version'), '2\n');

    const snapshot = (await desktop.operate(HOST_ID, 'snapshot')).body as MachineSnapshot;
    const grant = await desktop.operate(HOST_ID, 'policy/grant', {
      scope: 'slack-api',
      account: ACCOUNT,
      permissions: ['any'],
    });

    expect(snapshot.policy_format).toBe('NEWER');
    expect((grant.body as { code: string }).code).toBe('POLICY_FORMAT_NEWER');
    expect(readHostPolicy(desktop, HOST_ID)).toEqual(DESKTOP_ONLY_POLICY);
  });

  it('clear an account from the store every host shares, and remove its grants from the policy named alone', async () => {
    const desktop = await startOperatedDesktop();
    await storeAccount(desktop, 'slack', ACCOUNT);
    const body = { scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] };
    await desktop.operate(HOST_ID, 'policy/grant', body);
    await desktop.operate(OTHER_HOST_ID, 'policy/grant', body);

    const cleared = snapshotOf(
      await desktop.operate(HOST_ID, 'credentials/clear', { service: 'slack', account: ACCOUNT })
    );
    const other = (await desktop.operate(OTHER_HOST_ID, 'snapshot')).body as MachineSnapshot;

    expect(cleared).toMatchObject({ accounts: [], grants: [] });
    expect(other).toMatchObject({
      accounts: [],
      grants: [{ scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] }],
    });
    expect(readHostPolicy(desktop, OTHER_HOST_ID)['rules']).toContainEqual({
      [accountScopeKey('slack-api', ACCOUNT)]: ['slack-read-all'],
    });
  });

  it('register a service in this computer’s own config, for every host', async () => {
    const desktop = await startOperatedDesktop();

    const registered = await desktop.operate(HOST_ID, 'services/register', {
      domain: 'api.example.com',
      scheme: 'https',
    });
    const catalog = (await desktop.operate(OTHER_HOST_ID, 'catalog')).body as { services: { name: string }[] };

    expect(registered.status).toBe(200);
    expect(catalog.services.at(-1)?.name).toBe('custom_https_api_example_com');
    expect(
      (
        JSON.parse(
          readFileSync(join(desktop.layout.configuration.latchkeyDirectory, 'config.json'), 'utf-8')
        ) as JsonObject
      )['registeredServices']
    ).toHaveProperty('custom_https_api_example_com');
  });
});

describe('the agent listener of a computer', () => {
  it('serves no operation', async () => {
    const desktop = await startOperatedDesktop();
    const headers = {
      'X-Latchkey-Gateway-Password': DESKTOP_GATEWAY_PASSWORD,
      'X-Latchkey-Gateway-Permissions-Override': desktop.layout.adminToken,
      [DOORWAY_HOST_HEADER]: HOST_ID,
    };

    for (const name of OPERATION_NAMES) {
      for (const method of ['GET', 'POST']) {
        const answer = await requestOverTcp('127.0.0.1', desktop.agentPort, {
          method,
          path: `/doorway/v1/${name.replaceAll('.', '/')}`,
          headers,
          body: method === 'POST' ? '{}' : undefined,
        });
        expect(answer.status, `${method} ${name}`).toBe(404);
      }
    }
  });
});
