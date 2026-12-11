import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readdirSync, readFileSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

import { EncryptedStorage, generateKey, type CliResult } from 'latchkey';
import { describe, expect, it } from 'vitest';

import { readPolicyFingerprint } from '../src/machine/files.js';
import { accountScopeKey, buildAccountGrant, buildAccountScopeSchema } from '../src/policy/accountScopes.js';
import type { JsonObject } from '../src/policy/json.js';
import { machineSeedPolicy } from '../src/policy/machinePolicy.js';
import { MachineStore, type OperationHost } from '../src/operations/host.js';
import { machinePolicyLocation } from '../src/operations/policyLocation.js';
import { createOperationsRoute } from '../src/operations/route.js';
import {
  OPERATION_BODY_LIMIT_BYTES,
  OPERATION_NAMES,
  type CatalogService,
  type MachineCatalog,
  type MachineSnapshot,
} from '../src/operations/types.js';
import type { RunningDoorway } from '../src/running.js';
import { SerialQueue } from '../src/serialQueue.js';
import type { DoorwayStatus } from '../src/status.js';
import {
  createRecordingLogger,
  holdLatchkeyCommands,
  installStandInPlugin,
  listStoredAccounts,
  makeMachineLayout,
  makeOperationHost,
  makeTemporaryDirectory,
  readMachineKey,
  requestOverSocket,
  requestOverTcp,
  runLatchkey,
  sendDocument,
  sendOperation,
  serveOperations,
  serveOwnerRoute,
  startMachine,
  storeBearerToken,
  writeGatedStandInCurl,
  writeMachineFile,
  writeStandInCurl,
  type MachineLayout,
  type OperationAnswer,
  type RecordingLogger,
  type SendOperation,
} from './support.js';

const ACCOUNT = 'alice@example.com';
const OTHER_ACCOUNT = 'bob@example.com';
const AWS_KEY_ID = 'AKIAIOSFODNN7EXAMPLE';
const AWS_SECRET = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY';
const CUSTOM_SERVICE = 'custom_https_api_example_com';

interface StartedMachine {
  readonly layout: MachineLayout;
  readonly doorway: RunningDoorway;
  readonly logger: RecordingLogger;
  operate(operationPath: string, body?: unknown): Promise<OperationAnswer>;
  snapshot(): Promise<MachineSnapshot>;
}

interface MachineOptions {
  /** The status every request the stand-in for curl is asked answers, which is what an account's check comes to. */
  readonly curlStatusCode?: number;
  readonly curlDelaySeconds?: number;
  /** A file the stand-in for curl answers nothing without, which holds an account's check until it is there. */
  readonly curlGatePath?: string;
  /** Runs once the machine's directory is there and before its doorway starts. */
  readonly prepare?: (layout: MachineLayout) => void;
}

async function startOperatedMachine(options: MachineOptions = {}): Promise<StartedMachine> {
  const bare = makeMachineLayout();
  const layout: MachineLayout = {
    ...bare,
    configuration: {
      ...bare.configuration,
      latchkeyVariables: {
        LATCHKEY_CURL:
          options.curlGatePath === undefined
            ? writeStandInCurl(options.curlStatusCode ?? 200, options.curlDelaySeconds)
            : writeGatedStandInCurl(options.curlStatusCode ?? 200, options.curlGatePath),
      },
    },
  };
  options.prepare?.(layout);
  const logger = createRecordingLogger();
  const doorway = await startMachine(layout, logger);
  const operate = (operationPath: string, body?: unknown): Promise<OperationAnswer> =>
    sendOperation(layout.configuration.ownerSocketPath, operationPath, body);
  return {
    layout,
    doorway,
    logger,
    operate,
    snapshot: async () => {
      const answer = await operate('snapshot');
      expect(answer.status).toBe(200);
      return answer.body as MachineSnapshot;
    },
  };
}

/** Write a machine's policy with the stamp of the format this build writes one in. */
function writePolicyFile(layout: MachineLayout, policy: JsonObject): void {
  writeMachineFile(layout, 'permissions.json', JSON.stringify(policy));
  writeMachineFile(layout, 'permissions-format-version', '2\n');
}

/** The policy a doorway gives a machine that has none, with more rules and schemas beside what it starts from. */
function seededPolicyWith(rules: readonly JsonObject[], schemas: JsonObject): JsonObject {
  const seed = machineSeedPolicy();
  return {
    rules: [...(seed['rules'] as JsonObject[]), ...rules],
    schemas: { ...(seed['schemas'] as JsonObject), ...schemas },
  };
}

function readPolicyText(layout: MachineLayout): string {
  return readFileSync(join(layout.latchkeyDirectory, 'permissions.json'), 'utf-8');
}

function readPolicyFile(layout: MachineLayout): JsonObject {
  return JSON.parse(readFileSync(join(layout.latchkeyDirectory, 'permissions.json'), 'utf-8')) as JsonObject;
}

function readConfigFile(layout: MachineLayout): {
  readonly registeredServices: JsonObject;
  readonly settings: JsonObject;
} {
  return JSON.parse(readFileSync(join(layout.latchkeyDirectory, 'config.json'), 'utf-8')) as {
    registeredServices: JsonObject;
    settings: JsonObject;
  };
}

async function storeAccount(machine: StartedMachine, serviceName: string, account: string): Promise<void> {
  await storeBearerToken(
    machine.layout.latchkeyDirectory,
    readMachineKey(machine.layout),
    serviceName,
    account,
    'token-51903'
  );
}

function policyHoldingGrants(grants: readonly (readonly [string, string, readonly string[]])[]): JsonObject {
  const written = grants.map(([scope, account, permissions]) => buildAccountGrant(scope, account, permissions, null));
  return {
    rules: written.map((grant) => ({ [grant.ruleKey]: grant.permissions })),
    schemas: Object.assign({}, ...written.map((grant) => grant.schemas)) as JsonObject,
  };
}

function codeOf(answer: OperationAnswer): unknown {
  return (answer.body as { code?: unknown }).code;
}

async function readCatalog(machine: StartedMachine): Promise<MachineCatalog> {
  const answer = await machine.operate('catalog');
  expect(answer.status).toBe(200);
  return answer.body as MachineCatalog;
}

function serviceNamed(catalog: MachineCatalog, name: string): CatalogService {
  const service = catalog.services.find((candidate) => candidate.name === name);
  if (service === undefined) {
    throw new Error(`The catalog has no service named ${name}.`);
  }
  return service;
}

describe('the status of a doorway that serves operations', () => {
  it('names each operation, and the version of the catalog the snapshot names', async () => {
    const machine = await startOperatedMachine();

    const status = (await machine.operate('status')).body as DoorwayStatus;

    expect(status.operations).toEqual([...OPERATION_NAMES]);
    expect(status.catalog_version).toBe((await machine.snapshot()).catalog_version);
    expect(status.catalog_version).toMatch(/^[0-9a-f]{64}$/);
  });

  it('names no version of the catalog, and says nothing of it in the log, when the store cannot be read', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writeMachineFile(layout, 'machine_encryption_key', `${generateKey()}\n`);
        writeMachineFile(layout, 'credentials.json.enc', 'a store under some other key');
      },
    });
    const linesBefore = machine.logger.lines.length;

    const status = (await machine.operate('status')).body as DoorwayStatus;

    expect(status.catalog_version).toBeNull();
    expect(machine.logger.lines.slice(linesBefore)).toEqual([]);
  });

  it('names no version of the catalog, and logs why, when the plugins cannot be listed', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        // A file where the directory of the plugins is, which cannot be listed.
        writeMachineFile(layout, 'plugins', '');
      },
    });
    const linesBefore = machine.logger.lines.length;

    const status = (await machine.operate('status')).body as DoorwayStatus;

    expect(status.catalog_version).toBeNull();
    const lines = machine.logger.lines.slice(linesBefore);
    expect(lines).toContainEqual(expect.stringMatching(/^WARNING The plugins of this machine could not be listed: .*ENOTDIR/));
    expect(lines).toContainEqual(expect.stringMatching(/^ERROR No version of the catalog could be read: /));
  });
});

describe('the snapshot', () => {
  it('is empty on a machine that holds nothing', async () => {
    const machine = await startOperatedMachine();

    expect(await machine.snapshot()).toEqual({
      catalog_version: (await readCatalog(machine)).version,
      is_store_shared: false,
      policy_format: 'CURRENT',
      accounts: [],
      grants: [],
      limited_grants: [],
      own_permissions: [],
      routes: [],
      grants_before_split: null,
    });
  });

  it('answers the accounts, the grants and the routes, and what the policy held for the computers before the split', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        const granted = policyHoldingGrants([
          ['slack-api', ACCOUNT, ['slack-read-all']],
          ['github-rest-api', '', ['github-read-all']],
          ['no-such-scope', ACCOUNT, ['any']],
        ]);
        writeMachineFile(
          layout,
          'permissions.json',
          JSON.stringify({
            rules: [
              { 'latchkey-self': ['latchkey-self-read-devices', 'minds-file-server-read-host-3f9c:/home/me/notes'] },
              ...(granted['rules'] as JsonObject[]),
              { 'linear-api': ['any'] },
            ],
            schemas: {
              ...(granted['schemas'] as JsonObject),
              'minds-file-server-read-host-3f9c:/home/me/notes': {},
              'minds-workspaces-list': {},
            },
          })
        );
        writeMachineFile(layout, 'permissions-format-version', '1\n');
        writeMachineFile(
          layout,
          'proxyRules.json',
          '{"slack":["host-3f9c","self"],"github":["self"],"aws":["host-3f9c"]}'
        );
      },
    });
    await storeAccount(machine, 'slack', ACCOUNT);
    await storeAccount(machine, 'slack', '');
    await storeAccount(machine, 'github', OTHER_ACCOUNT);

    const snapshot = await machine.snapshot();

    expect(snapshot.accounts).toEqual([
      { service: 'github', account: OTHER_ACCOUNT, credential_type: 'rawCurl' },
      { service: 'slack', account: '', credential_type: 'rawCurl' },
      { service: 'slack', account: ACCOUNT, credential_type: 'rawCurl' },
    ]);
    expect(snapshot.grants).toEqual([
      { scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] },
      { scope: 'github-rest-api', account: '', permissions: ['github-read-all'] },
      { scope: 'no-such-scope', account: ACCOUNT, permissions: ['any'] },
    ]);
    expect(snapshot.own_permissions).toEqual([]);
    expect(snapshot.grants_before_split).toEqual({
      rules: [{ 'latchkey-self': ['minds-file-server-read-host-3f9c:/home/me/notes'] }],
      schemas: { 'minds-file-server-read-host-3f9c:/home/me/notes': {}, 'minds-workspaces-list': {} },
    });
    expect(snapshot.policy_format).toBe('CURRENT');
    expect(snapshot.routes).toEqual([
      { service: 'aws', route: ['host-3f9c'] },
      { service: 'slack', route: ['host-3f9c', 'self'] },
    ]);
  });

  it('says a policy a newer build wrote is NEWER, and one that was not brought up to date is OLD', async () => {
    const newer = await startOperatedMachine({
      prepare: (layout) => {
        writeMachineFile(layout, 'permissions.json', '{"rules":[]}');
        writeMachineFile(layout, 'permissions-format-version', '7\n');
      },
    });
    const old = await startOperatedMachine();
    writeMachineFile(old.layout, 'permissions-format-version', '1\n');

    expect((await newer.snapshot()).policy_format).toBe('NEWER');
    expect((await old.snapshot()).policy_format).toBe('OLD');
  });

  it('is refused on a machine whose key does not open its store', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writeMachineFile(layout, 'machine_encryption_key', `${generateKey()}\n`);
        writeMachineFile(layout, 'credentials.json.enc', 'a store under some other key');
      },
    });

    const answer = await machine.operate('snapshot');

    expect(answer.status).toBe(503);
    expect(answer.body).toEqual({ code: 'STORE_UNAVAILABLE', error: expect.any(String) as string, detail: null });
  });
});

describe('the header that names a host', () => {
  it('is ignored by a machine, which has one policy', async () => {
    const machine = await startOperatedMachine();
    await storeAccount(machine, 'slack', ACCOUNT);

    const answer = await sendOperation(
      machine.layout.configuration.ownerSocketPath,
      'policy/grant',
      { scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] },
      { 'X-Doorway-Host': 'host-of-some-other-machine' }
    );

    expect(answer.status).toBe(200);
    expect(readPolicyFile(machine.layout)['rules']).toContainEqual({
      [accountScopeKey('slack-api', ACCOUNT)]: ['slack-read-all'],
    });
  });
});

describe('the catalog', () => {
  it('lists the bundled services in their order, with how each is signed in to', async () => {
    const machine = await startOperatedMachine();

    const catalog = await readCatalog(machine);

    expect(catalog.services.slice(0, 3).map((service) => service.name)).toEqual(['slack', 'discord', 'github']);
    expect(catalog.services.every((service) => service.kind === 'BUILT_IN')).toBe(true);
    expect(catalog.services.map((service) => service.name)).not.toContain('notion');
    const github = serviceNamed(catalog, 'github');
    expect(github.display_name).toBe('GitHub');
    expect(github.scopes.map((scope) => scope.scope)).toEqual(['github-rest-api', 'github-graphql-api', 'github-git']);
    expect(github.registration).toBeNull();
    expect(serviceNamed(catalog, 'aws').sign_in).toEqual({
      is_browser_supported: false,
      is_system_browser_supported: false,
      credential_fields: ['access-key-id', 'secret-access-key'],
    });
    expect(serviceNamed(catalog, 'notion-mcp').sign_in).toEqual({
      is_browser_supported: true,
      is_system_browser_supported: true,
      credential_fields: ['token'],
    });
  });

  it('lists no permission that covers a whole scope, and marks the ones every grant carries', async () => {
    const machine = await startOperatedMachine();

    const permissions = serviceNamed(await readCatalog(machine), 'notion-mcp').scopes.flatMap(
      (scope) => scope.permissions
    );

    expect(permissions.map((permission) => permission.name)).not.toContain('any');
    expect(permissions.filter((permission) => permission.is_implicit).map((permission) => permission.name)).toEqual([
      'notion-mcp-session',
    ]);
  });

  it('has a version that is the digest of its services', async () => {
    const machine = await startOperatedMachine();

    const catalog = await readCatalog(machine);

    expect(catalog.version).toBe(createHash('sha256').update(JSON.stringify(catalog.services)).digest('hex'));
  });

  it('changes its version when a service is registered, and not when an account is added', async () => {
    const machine = await startOperatedMachine();
    const versionBefore = (await readCatalog(machine)).version;

    const added = await machine.operate('credentials/add', {
      service: 'slack',
      account: ACCOUNT,
      values: { token: 'xoxb-63117' },
    });
    const versionAfterAccount = (await readCatalog(machine)).version;
    const registered = await machine.operate('services/register', { domain: 'api.example.com', scheme: 'https' });
    const catalogAfterRegistration = await readCatalog(machine);

    expect(added.status).toBe(200);
    expect(versionAfterAccount).toBe(versionBefore);
    expect(registered.status).toBe(200);
    expect(catalogAfterRegistration.version).not.toBe(versionBefore);
    expect((registered.body as { snapshot: MachineSnapshot }).snapshot.catalog_version).toBe(
      catalogAfterRegistration.version
    );
  });

  it('lists a registered service after the bundled ones, with how it was registered', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writeMachineFile(
          layout,
          'config.json',
          JSON.stringify({
            registeredServices: {
              custom_https_mcp_example_com: {
                baseApiUrl: 'https://mcp.example.com/',
                loginUrl: 'https://mcp.example.com/authorize',
                loginFlow: {
                  name: 'mcp',
                  params: {
                    mcpEndpoint: 'https://mcp.example.com/mcp',
                    tokenEndpoint: 'https://mcp.example.com/token',
                    registrationEndpoint: 'https://mcp.example.com/register',
                  },
                },
              },
              [CUSTOM_SERVICE]: { baseApiUrl: 'https://api.example.com/', mindsCredentialHeader: 'X-Api-Key: {token}' },
              custom_broken: { baseApiUrl: 'not a url' },
            },
          })
        );
      },
    });

    const catalog = await readCatalog(machine);

    expect(catalog.services.slice(-2)).toEqual([
      {
        name: CUSTOM_SERVICE,
        display_name: 'https://api.example.com',
        kind: 'REGISTERED',
        scopes: [
          {
            scope: CUSTOM_SERVICE,
            display_name: 'https://api.example.com',
            description: 'Requests to https://api.example.com/.',
            permissions: [],
          },
        ],
        sign_in: { is_browser_supported: false, is_system_browser_supported: false, credential_fields: ['token'] },
        registration: { origin: 'https://api.example.com', login: null, credential_header: 'X-Api-Key: {token}' },
      },
      {
        name: 'custom_https_mcp_example_com',
        display_name: 'https://mcp.example.com',
        kind: 'REGISTERED',
        scopes: [
          {
            scope: 'custom_https_mcp_example_com',
            display_name: 'https://mcp.example.com',
            description: 'Requests to https://mcp.example.com/.',
            permissions: [],
          },
        ],
        sign_in: { is_browser_supported: true, is_system_browser_supported: true, credential_fields: ['token'] },
        registration: {
          origin: 'https://mcp.example.com',
          login: {
            url: 'https://mcp.example.com/authorize',
            flow: 'mcp',
            flow_params: {
              mcpEndpoint: 'https://mcp.example.com/mcp',
              tokenEndpoint: 'https://mcp.example.com/token',
              registrationEndpoint: 'https://mcp.example.com/register',
            },
          },
          credential_header: null,
        },
      },
    ]);
  });

  it('lists a plugin’s service while the plugin is loaded, and is built without it once the plugin is set aside', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        installStandInPlugin(layout.latchkeyDirectory, 'strava', 'Strava');
      },
    });

    const withPlugin = await readCatalog(machine);
    // The plugin as an install leaves it at another commit, which this latchkey cannot load.
    const pluginDirectory = join(machine.layout.latchkeyDirectory, 'plugins', 'strava');
    writeFileSync(join(pluginDirectory, 'package.json'), '{ this is not json');
    writeFileSync(join(pluginDirectory, '.mngr-latchkey-commit'), '58a606f352e0bf233133f567df7e2f37eb28cb45\n');
    const withoutPlugin = await readCatalog(machine);

    expect(serviceNamed(withPlugin, 'strava')).toEqual({
      name: 'strava',
      display_name: 'Strava',
      kind: 'PLUGIN',
      scopes: [
        {
          scope: 'strava',
          display_name: 'Strava',
          description: 'Requests to https://www.strava.com/.',
          permissions: [],
        },
      ],
      sign_in: { is_browser_supported: false, is_system_browser_supported: false, credential_fields: ['cookie'] },
      registration: null,
    });
    expect(withoutPlugin.services.map((service) => service.name)).not.toContain('strava');
    expect(withoutPlugin.version).not.toBe(withPlugin.version);
    expect(((await machine.operate('status')).body as DoorwayStatus).plugins).toEqual([
      { name: 'strava', state: 'SET_ASIDE' },
    ]);
  });
});

describe('policy/grant', () => {
  it('writes the rule, the schema that gates it on the account, and the scope’s implicit permissions', async () => {
    const machine = await startOperatedMachine();
    await storeAccount(machine, 'notion-mcp', ACCOUNT);

    const answer = await machine.operate('policy/grant', {
      scope: 'notion-mcp-api',
      account: ACCOUNT,
      permissions: ['notion-mcp-search'],
    });

    const ruleKey = accountScopeKey('notion-mcp-api', ACCOUNT);
    expect(answer.status).toBe(200);
    expect((answer.body as { snapshot: MachineSnapshot }).snapshot.grants).toEqual([
      { scope: 'notion-mcp-api', account: ACCOUNT, permissions: ['notion-mcp-search', 'notion-mcp-session'] },
    ]);
    expect(readPolicyFile(machine.layout)).toEqual(
      seededPolicyWith([{ [ruleKey]: ['notion-mcp-search', 'notion-mcp-session'] }], {
        [ruleKey]: buildAccountScopeSchema('notion-mcp-api', ACCOUNT),
      })
    );
    expect(readFileSync(join(machine.layout.latchkeyDirectory, 'permissions-format-version'), 'utf-8')).toBe('2\n');
  });

  it('replaces what the account held for the scope, and keeps everything else the policy holds', async () => {
    const held = policyHoldingGrants([
      ['slack-api', ACCOUNT, ['slack-read-all', 'slack-chat-write']],
      ['slack-api', OTHER_ACCOUNT, ['slack-read-all']],
    ]);
    const heldOnSeed = seededPolicyWith(held['rules'] as JsonObject[], held['schemas'] as JsonObject);
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writePolicyFile(layout, { include: ['elsewhere.json'], ...heldOnSeed });
      },
    });
    await storeAccount(machine, 'slack', ACCOUNT);

    const answer = await machine.operate('policy/grant', {
      scope: 'slack-api',
      account: ACCOUNT,
      permissions: ['any'],
    });

    expect(answer.status).toBe(200);
    expect(readPolicyFile(machine.layout)).toEqual({
      include: ['elsewhere.json'],
      ...seededPolicyWith(
        [
          { [accountScopeKey('slack-api', ACCOUNT)]: ['any'] },
          { [accountScopeKey('slack-api', OTHER_ACCOUNT)]: ['slack-read-all'] },
        ],
        held['schemas'] as JsonObject
      ),
    });
  });

  it('writes the definition of a scope the permission library does not define', async () => {
    const machine = await startOperatedMachine();
    await machine.operate('services/register', { domain: 'api.example.com', scheme: 'https' });
    await storeAccount(machine, CUSTOM_SERVICE, '');

    const answer = await machine.operate('policy/grant', { scope: CUSTOM_SERVICE, account: '', permissions: ['any'] });

    expect(answer.status).toBe(200);
    expect((readPolicyFile(machine.layout)['schemas'] as JsonObject)[CUSTOM_SERVICE]).toEqual({
      properties: { domain: { const: 'api.example.com' }, protocol: { const: 'https' } },
      required: ['domain', 'protocol'],
    });
  });

  it('leaves the same state and answers the same when it is delivered twice', async () => {
    const machine = await startOperatedMachine();
    await storeAccount(machine, 'slack', ACCOUNT);
    const body = { scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] };

    const first = await machine.operate('policy/grant', body);
    const policyAfterFirst = readFileSync(join(machine.layout.latchkeyDirectory, 'permissions.json'));
    const second = await machine.operate('policy/grant', body);

    expect(first.status).toBe(200);
    expect(second).toEqual(first);
    expect(readFileSync(join(machine.layout.latchkeyDirectory, 'permissions.json')).equals(policyAfterFirst)).toBe(
      true
    );
  });

  it.each([
    [{ scope: 'slack-api', account: ACCOUNT, permissions: [] }, 400, 'BAD_REQUEST'],
    [{ scope: 'slack-api', account: ACCOUNT, permissions: ['github-read-all'] }, 400, 'BAD_REQUEST'],
    [{ scope: 'notion-mcp-api', account: ACCOUNT, permissions: ['notion-mcp-session'] }, 400, 'BAD_REQUEST'],
    [{ scope: 'slack-api', account: ACCOUNT }, 400, 'BAD_REQUEST'],
    [{ scope: 'slack-api', account: ACCOUNT, permissions: ['any'], also: 1 }, 400, 'BAD_REQUEST'],
    [{ scope: 'nope-api', account: ACCOUNT, permissions: ['any'] }, 404, 'UNKNOWN_SERVICE'],
    [{ scope: 'slack-api', account: OTHER_ACCOUNT, permissions: ['any'] }, 409, 'ACCOUNT_NOT_STORED'],
  ])('refuses %j with %i %s, and writes nothing', async (body, status, code) => {
    const machine = await startOperatedMachine();
    await storeAccount(machine, 'slack', ACCOUNT);
    await storeAccount(machine, 'notion-mcp', ACCOUNT);
    const policyBefore = readPolicyText(machine.layout);

    const answer = await machine.operate('policy/grant', body);

    expect(answer.status).toBe(status);
    expect(answer.body).toEqual({ code, error: expect.any(String) as string, detail: null });
    expect(readPolicyText(machine.layout)).toBe(policyBefore);
  });

  it.each([
    ['1\n', 'POLICY_FORMAT_OLD'],
    ['7\n', 'POLICY_FORMAT_NEWER'],
  ])('refuses to write a policy that is stamped %j once the doorway runs, with %s', async (stamp, code) => {
    const machine = await startOperatedMachine();
    writeMachineFile(machine.layout, 'permissions-format-version', stamp);
    await storeAccount(machine, 'slack', ACCOUNT);
    const policyBefore = readPolicyText(machine.layout);

    const answer = await machine.operate('policy/grant', {
      scope: 'slack-api',
      account: ACCOUNT,
      permissions: ['any'],
    });

    expect(answer.status).toBe(409);
    expect(codeOf(answer)).toBe(code);
    expect(readPolicyText(machine.layout)).toBe(policyBefore);
  });
});

describe('policy/toggle', () => {
  const toggle = (machine: StartedMachine, permission: string, isEnabled: boolean): Promise<OperationAnswer> =>
    machine.operate('policy/toggle', { scope: 'slack-api', account: ACCOUNT, permission, is_enabled: isEnabled });

  it('writes the whole set in the catalog’s order, and removes the rule with the last permission', async () => {
    const machine = await startOperatedMachine();
    const ruleKey = accountScopeKey('slack-api', ACCOUNT);

    await toggle(machine, 'slack-chat-read', true);
    expect(readPolicyFile(machine.layout)).toEqual(
      seededPolicyWith([{ [ruleKey]: ['slack-chat-read'] }], { [ruleKey]: buildAccountScopeSchema('slack-api', ACCOUNT) })
    );

    await toggle(machine, 'slack-write-all', true);
    expect(readPolicyFile(machine.layout)['rules']).toEqual(
      seededPolicyWith([{ [ruleKey]: ['slack-write-all', 'slack-chat-read'] }], {})['rules']
    );

    await toggle(machine, 'slack-chat-read', false);
    const last = await toggle(machine, 'slack-write-all', false);
    expect(readPolicyFile(machine.layout)['rules']).toEqual(machineSeedPolicy()['rules']);
    expect((last.body as { snapshot: MachineSnapshot }).snapshot.grants).toEqual([]);
  });

  it('keeps both permissions of two toggles sent at once', async () => {
    const machine = await startOperatedMachine();

    const [first, second] = await Promise.all([
      toggle(machine, 'slack-chat-read', true),
      toggle(machine, 'slack-search', true),
    ]);

    expect([first.status, second.status]).toEqual([200, 200]);
    expect(readPolicyFile(machine.layout)['rules']).toContainEqual({
      [accountScopeKey('slack-api', ACCOUNT)]: ['slack-chat-read', 'slack-search'],
    });
  });

  it('writes nothing for a turn that changes nothing', async () => {
    const machine = await startOperatedMachine();
    await toggle(machine, 'slack-chat-read', true);
    const policyPath = join(machine.layout.latchkeyDirectory, 'permissions.json');
    const longAgo = new Date('2020-01-01T00:00:00Z');
    utimesSync(policyPath, longAgo, longAgo);

    const alreadyOn = await toggle(machine, 'slack-chat-read', true);
    const alreadyOff = await toggle(machine, 'slack-chat-write', false);

    expect([alreadyOn.status, alreadyOff.status]).toEqual([200, 200]);
    expect(statSync(policyPath).mtime).toEqual(longAgo);
  });

  it.each([
    ['1\n', 'POLICY_FORMAT_OLD'],
    ['7\n', 'POLICY_FORMAT_NEWER'],
  ])('refuses to write a policy that is stamped %j once the doorway runs, with %s', async (stamp, code) => {
    const machine = await startOperatedMachine();
    writeMachineFile(machine.layout, 'permissions-format-version', stamp);
    const policyBefore = readPolicyText(machine.layout);

    const answer = await toggle(machine, 'slack-chat-read', true);

    expect([answer.status, codeOf(answer)]).toEqual([409, code]);
    expect(readPolicyText(machine.layout)).toBe(policyBefore);
  });

  it('turns off a permission under a scope the catalog no longer lists, and removes a rule left with none', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writePolicyFile(
          layout,
          policyHoldingGrants([
            ['gone-api', ACCOUNT, ['gone-read-all', 'gone-write-all']],
            ['gone-api', OTHER_ACCOUNT, ['gone-read-all']],
          ])
        );
      },
    });
    const turnOff = (permission: string): Promise<OperationAnswer> =>
      machine.operate('policy/toggle', { scope: 'gone-api', account: ACCOUNT, permission, is_enabled: false });

    const first = await turnOff('gone-read-all');
    const again = await turnOff('gone-read-all');
    const last = await turnOff('gone-write-all');
    const turnedOn = await machine.operate('policy/toggle', {
      scope: 'gone-api',
      account: ACCOUNT,
      permission: 'gone-read-all',
      is_enabled: true,
    });

    expect(first.status).toBe(200);
    expect(again).toEqual(first);
    expect((first.body as { snapshot: MachineSnapshot }).snapshot.grants).toEqual([
      { scope: 'gone-api', account: ACCOUNT, permissions: ['gone-write-all'] },
      { scope: 'gone-api', account: OTHER_ACCOUNT, permissions: ['gone-read-all'] },
    ]);
    expect((last.body as { snapshot: MachineSnapshot }).snapshot.grants).toEqual([
      { scope: 'gone-api', account: OTHER_ACCOUNT, permissions: ['gone-read-all'] },
    ]);
    expect([turnedOn.status, codeOf(turnedOn)]).toEqual([404, 'UNKNOWN_SERVICE']);
  });

  it('refuses a scope and a permission the catalog does not know', async () => {
    const machine = await startOperatedMachine();

    const unknownScope = await machine.operate('policy/toggle', {
      scope: 'nope-api',
      account: ACCOUNT,
      permission: 'any',
      is_enabled: true,
    });
    const unknownPermission = await toggle(machine, 'github-read-all', true);

    expect([unknownScope.status, codeOf(unknownScope)]).toEqual([404, 'UNKNOWN_SERVICE']);
    expect([unknownPermission.status, codeOf(unknownPermission)]).toEqual([400, 'BAD_REQUEST']);
  });
});

describe('policy/route', () => {
  const rulesPathOf = (machine: StartedMachine): string => join(machine.layout.latchkeyDirectory, 'proxyRules.json');
  const route = (machine: StartedMachine, service: string, hops: readonly string[]): Promise<OperationAnswer> =>
    machine.operate('policy/route', { service, route: hops });

  it('writes the rules file alone, with each service’s route in it, and answers the routes', async () => {
    const machine = await startOperatedMachine();
    const policyBefore = readPolicyText(machine.layout);

    await route(machine, 'slack', ['host-3f9c', 'self']);
    const answer = await route(machine, 'github', ['host-77aa', 'host-3f9c']);

    expect(answer.status).toBe(200);
    expect((answer.body as { snapshot: MachineSnapshot }).snapshot.routes).toEqual([
      { service: 'github', route: ['host-77aa', 'host-3f9c'] },
      { service: 'slack', route: ['host-3f9c', 'self'] },
    ]);
    expect(readFileSync(rulesPathOf(machine), 'utf-8')).toBe(
      '{\n  "github": [\n    "host-77aa",\n    "host-3f9c"\n  ],\n  "slack": [\n    "host-3f9c",\n    "self"\n  ]\n}\n'
    );
    expect(statSync(rulesPathOf(machine)).mode & 0o777).toBe(0o600);
    expect(readPolicyText(machine.layout)).toBe(policyBefore);
    expect((answer.body as { snapshot: MachineSnapshot }).snapshot.grants_before_split).toBeNull();
  });

  it('takes a service whose requests leave from the machine alone out of the file', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writeMachineFile(layout, 'proxyRules.json', '{"slack":["host-3f9c","self"],"github":["host-3f9c"]}');
      },
    });

    const answer = await route(machine, 'slack', ['self']);

    expect((answer.body as { snapshot: MachineSnapshot }).snapshot.routes).toEqual([
      { service: 'github', route: ['host-3f9c'] },
    ]);
    expect(JSON.parse(readFileSync(rulesPathOf(machine), 'utf-8'))).toEqual({ github: ['host-3f9c'] });
  });

  it('leaves the same file and answers the same when it is delivered twice, and writes nothing the second time', async () => {
    const machine = await startOperatedMachine();

    const first = await route(machine, 'slack', ['host-3f9c']);
    const longAgo = new Date('2020-01-01T00:00:00Z');
    utimesSync(rulesPathOf(machine), longAgo, longAgo);
    const second = await route(machine, 'slack', ['host-3f9c']);
    const toTheMachine = await route(machine, 'github', ['self']);

    expect(first.status).toBe(200);
    expect(second).toEqual(first);
    expect(toTheMachine).toEqual(first);
    expect(statSync(rulesPathOf(machine)).mtime).toEqual(longAgo);
  });

  it('creates no rules file for a route that sends nothing anywhere', async () => {
    const machine = await startOperatedMachine();

    const answer = await route(machine, 'slack', ['self']);

    expect(answer.status).toBe(200);
    expect(existsSync(rulesPathOf(machine))).toBe(false);
  });

  it.each<{ name: string; hops: readonly string[] }>([
    { name: 'names a place twice', hops: ['host-3f9c', 'host-3f9c'] },
    { name: 'names the machine itself twice', hops: ['self', 'self'] },
    { name: 'names the machine itself anywhere but last', hops: ['self', 'host-3f9c'] },
    { name: 'names no place', hops: [] },
    { name: 'names what is no computer', hops: ['not a device', 'self'] },
  ])('refuses a route that $name, and writes nothing', async ({ hops }) => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writeMachineFile(layout, 'proxyRules.json', '{"slack":["host-3f9c"]}');
      },
    });

    const answer = await route(machine, 'slack', hops);

    expect(answer).toEqual({
      status: 422,
      body: { code: 'INVALID_ROUTE', error: expect.any(String) as string, detail: null },
    });
    expect(readFileSync(rulesPathOf(machine), 'utf-8')).toBe('{"slack":["host-3f9c"]}');
  });

  it.each([
    [{ service: 'nope', route: ['self'] }, 404, 'UNKNOWN_SERVICE'],
    [{ service: 'slack' }, 400, 'BAD_REQUEST'],
    [{ service: 'slack', route: 'self' }, 400, 'BAD_REQUEST'],
    [{ service: 'slack', route: ['self'], scope: 'slack-api' }, 400, 'BAD_REQUEST'],
  ])('refuses %j with %i %s', async (body, status, code) => {
    const machine = await startOperatedMachine();

    const answer = await machine.operate('policy/route', body);

    expect([answer.status, codeOf(answer)]).toEqual([status, code]);
    expect(existsSync(rulesPathOf(machine))).toBe(false);
  });

  it('writes a rules file from before routes as routes, from the grants its policy held', async () => {
    const egressKey = 'desktop-egress:host-3f9c:slack-api';
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writeMachineFile(
          layout,
          'permissions.json',
          JSON.stringify({
            rules: [{ [egressKey]: ['any'] }],
            schemas: {
              [egressKey]: {
                allOf: [
                  { $ref: '#/$defs/slack-api' },
                  {
                    properties: {
                      customMetadata: { type: 'object', properties: { deviceId: { const: 'host-3f9c' } } },
                    },
                  },
                ],
              },
            },
          })
        );
        writeMachineFile(layout, 'permissions-format-version', '1\n');
        writeMachineFile(layout, 'proxyRules.json', '{"slack":true,"linear":true}');
      },
    });

    const answer = await route(machine, 'github', ['host-77aa']);

    expect(answer.status).toBe(200);
    expect(JSON.parse(readFileSync(rulesPathOf(machine), 'utf-8'))).toEqual({
      github: ['host-77aa'],
      slack: ['host-3f9c'],
    });
  });

  it('fails, and leaves the file as it is, when the rules it holds cannot be read as rules', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writeMachineFile(layout, 'proxyRules.json', '{"slack":"host-3f9c"}');
      },
    });

    const answer = await route(machine, 'github', ['host-77aa']);

    expect([answer.status, codeOf(answer)]).toEqual([500, 'INTERNAL_ERROR']);
    expect(readFileSync(rulesPathOf(machine), 'utf-8')).toBe('{"slack":"host-3f9c"}');
  });
});

describe('policy/grant with a computer to send the service’s requests out through', () => {
  const rulesOf = (machine: StartedMachine): unknown =>
    JSON.parse(readFileSync(join(machine.layout.latchkeyDirectory, 'proxyRules.json'), 'utf-8'));
  const grant = (machine: StartedMachine, deviceId: string): Promise<OperationAnswer> =>
    machine.operate('policy/grant', {
      scope: 'slack-api',
      account: ACCOUNT,
      permissions: ['slack-read-all'],
      proxy_device_id: deviceId,
    });

  it('puts that computer first on the route of the scope’s service, in the same change as the grant', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writeMachineFile(layout, 'proxyRules.json', '{"github":["host-77aa"]}');
      },
    });
    await storeAccount(machine, 'slack', ACCOUNT);

    const first = await grant(machine, 'host-3f9c');
    const second = await grant(machine, 'host-3f9c');

    expect(first.status).toBe(200);
    expect(second).toEqual(first);
    const snapshot = (first.body as { snapshot: MachineSnapshot }).snapshot;
    expect(snapshot.routes).toEqual([
      { service: 'github', route: ['host-77aa'] },
      { service: 'slack', route: ['host-3f9c', 'self'] },
    ]);
    expect(snapshot.grants).toEqual([{ scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] }]);
    expect(rulesOf(machine)).toEqual({ github: ['host-77aa'], slack: ['host-3f9c', 'self'] });
  });

  it.each<{ name: string; held: readonly string[]; expected: readonly string[] }>([
    { name: 'ahead of the places the route names', held: ['host-77aa', 'self'], expected: ['host-3f9c', 'host-77aa', 'self'] },
    { name: 'where it is, when the route names it already', held: ['host-77aa', 'host-3f9c'], expected: ['host-77aa', 'host-3f9c'] },
  ])('keeps that computer $name', async ({ held, expected }) => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writeMachineFile(layout, 'proxyRules.json', JSON.stringify({ slack: held }));
      },
    });
    await storeAccount(machine, 'slack', ACCOUNT);

    const answer = await grant(machine, 'host-3f9c');

    expect(answer.status).toBe(200);
    expect(rulesOf(machine)).toEqual({ slack: expected });
  });

  it.each([
    ['a computer that is none', 'not a device', ACCOUNT, 422, 'INVALID_ROUTE'],
    ['the machine itself', 'self', ACCOUNT, 422, 'INVALID_ROUTE'],
    ['an empty id', '', ACCOUNT, 400, 'BAD_REQUEST'],
    ['an account that is not stored', 'host-3f9c', OTHER_ACCOUNT, 409, 'ACCOUNT_NOT_STORED'],
  ])('refuses %s, and writes neither the route nor the grant', async (_name, deviceId, account, status, code) => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writeMachineFile(layout, 'proxyRules.json', '{"github":["host-77aa"]}');
      },
    });
    await storeAccount(machine, 'slack', ACCOUNT);
    const policyBefore = readPolicyText(machine.layout);

    const answer = await machine.operate('policy/grant', {
      scope: 'slack-api',
      account,
      permissions: ['slack-read-all'],
      proxy_device_id: deviceId,
    });

    expect([answer.status, codeOf(answer)]).toEqual([status, code]);
    expect(readPolicyText(machine.layout)).toBe(policyBefore);
    expect(readFileSync(join(machine.layout.latchkeyDirectory, 'proxyRules.json'), 'utf-8')).toBe(
      '{"github":["host-77aa"]}'
    );
  });
});

describe('policy/revoke', () => {
  it('removes every grant of one account of one service, and leaves the account stored', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writePolicyFile(
          layout,
          policyHoldingGrants([
            ['github-rest-api', ACCOUNT, ['github-read-all']],
            ['github-git', ACCOUNT, ['any']],
            ['github-rest-api', OTHER_ACCOUNT, ['github-read-all']],
            ['slack-api', ACCOUNT, ['slack-read-all']],
          ])
        );
      },
    });
    await storeAccount(machine, 'github', ACCOUNT);
    const body = { service: 'github', account: ACCOUNT };

    const first = await machine.operate('policy/revoke', body);
    const second = await machine.operate('policy/revoke', body);

    expect(first.status).toBe(200);
    expect(second).toEqual(first);
    const snapshot = (first.body as { snapshot: MachineSnapshot }).snapshot;
    expect(snapshot.grants).toEqual([
      { scope: 'github-rest-api', account: OTHER_ACCOUNT, permissions: ['github-read-all'] },
      { scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] },
    ]);
    expect(snapshot.accounts).toEqual([{ service: 'github', account: ACCOUNT, credential_type: 'rawCurl' }]);
  });

  it.each([
    ['1\n', 'POLICY_FORMAT_OLD'],
    ['7\n', 'POLICY_FORMAT_NEWER'],
  ])('refuses to write a policy that is stamped %j once the doorway runs, with %s', async (stamp, code) => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writePolicyFile(layout, policyHoldingGrants([['slack-api', ACCOUNT, ['slack-read-all']]]));
      },
    });
    writeMachineFile(machine.layout, 'permissions-format-version', stamp);
    const policyBefore = readPolicyText(machine.layout);

    const answer = await machine.operate('policy/revoke', { service: 'slack', account: ACCOUNT });

    expect([answer.status, codeOf(answer)]).toEqual([409, code]);
    expect(readPolicyText(machine.layout)).toBe(policyBefore);
    expect(policyBefore).toContain(accountScopeKey('slack-api', ACCOUNT));
  });

  it('removes the grants under the scope of a service the catalog no longer lists', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writePolicyFile(
          layout,
          policyHoldingGrants([
            ['gone-api', ACCOUNT, ['gone-read-all']],
            ['gone-api', OTHER_ACCOUNT, ['any']],
            ['slack-api', ACCOUNT, ['slack-read-all']],
          ])
        );
      },
    });
    const listed = ((await machine.operate('snapshot')).body as MachineSnapshot).grants;
    const body = { service: 'gone-api', account: ACCOUNT };

    const first = await machine.operate('policy/revoke', body);
    const second = await machine.operate('policy/revoke', body);

    expect(listed).toContainEqual({ scope: 'gone-api', account: ACCOUNT, permissions: ['gone-read-all'] });
    expect(first.status).toBe(200);
    expect(second).toEqual(first);
    expect((first.body as { snapshot: MachineSnapshot }).snapshot.grants).toEqual([
      { scope: 'gone-api', account: OTHER_ACCOUNT, permissions: ['any'] },
      { scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] },
    ]);
  });

  it('changes nothing for a service that is not known and holds no grant', async () => {
    const machine = await startOperatedMachine();
    const policyBefore = readPolicyText(machine.layout);

    const answer = await machine.operate('policy/revoke', { service: 'nope', account: ACCOUNT });

    expect(answer.status).toBe(200);
    expect(readPolicyText(machine.layout)).toBe(policyBefore);
  });
});

describe('credentials/add with typed values', () => {
  it('stores the account with latchkey’s own command, once the service says it works', async () => {
    const machine = await startOperatedMachine();

    const answer = await machine.operate('credentials/add', {
      service: 'aws',
      account: ACCOUNT,
      values: { 'access-key-id': AWS_KEY_ID, 'secret-access-key': `  ${AWS_SECRET}  ` },
    });

    expect(answer.status).toBe(200);
    expect((answer.body as { snapshot: MachineSnapshot }).snapshot.accounts).toEqual([
      { service: 'aws', account: ACCOUNT, credential_type: 'aws' },
    ]);
    expect(machine.logger.lines.join('\n')).not.toContain(AWS_SECRET);
    expect(machine.logger.lines.join('\n')).not.toContain(AWS_KEY_ID);
  });

  it('stores a token under the header a registered service names', async () => {
    const machine = await startOperatedMachine();
    await machine.operate('services/register', {
      domain: 'api.example.com',
      scheme: 'https',
      header: 'X-Api-Key: {token}',
    });

    const answer = await machine.operate('credentials/add', {
      service: CUSTOM_SERVICE,
      account: '',
      values: { token: 'key-70412' },
    });

    expect(answer.status).toBe(200);
    const store = new EncryptedStorage(readMachineKey(machine.layout)).readFile(
      join(machine.layout.latchkeyDirectory, 'credentials.json.enc')
    );
    expect(store).toContain('X-Api-Key: key-70412');
  });

  it('answers what latchkey said of a value it refuses, and stores nothing', async () => {
    const machine = await startOperatedMachine();

    const answer = await machine.operate('credentials/add', {
      service: 'aws',
      account: '',
      values: { 'access-key-id': 'not-a-key-id', 'secret-access-key': AWS_SECRET },
    });

    expect(answer.status).toBe(422);
    expect(answer.body).toEqual({
      code: 'CREDENTIALS_REFUSED',
      error: expect.any(String) as string,
      detail:
        "The provided access key ID doesn't look like an AWS access key ID (expected to start with AKIA or ASIA).",
    });
    expect((await machine.snapshot()).accounts).toEqual([]);
    expect(machine.logger.lines.join('\n')).not.toContain(AWS_SECRET);
  });

  it('says an account the service does not accept is unusable, and leaves its credential stored', async () => {
    const machine = await startOperatedMachine({ curlStatusCode: 401 });

    const answer = await machine.operate('credentials/add', {
      service: 'aws',
      account: '',
      values: { 'access-key-id': AWS_KEY_ID, 'secret-access-key': AWS_SECRET },
    });

    expect([answer.status, codeOf(answer)]).toEqual([422, 'CREDENTIALS_UNUSABLE']);
    expect((await machine.snapshot()).accounts).toEqual([{ service: 'aws', account: '', credential_type: 'aws' }]);
  });

  it('says an account whose check fails is unusable too, and leaves its credential stored', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        installStandInPlugin(layout.latchkeyDirectory, 'strava', 'Strava', { isCheckBroken: true });
      },
    });

    const answer = await machine.operate('credentials/add', {
      service: 'strava',
      account: ACCOUNT,
      values: { cookie: 'session=71840' },
    });

    expect([answer.status, codeOf(answer)]).toEqual([422, 'CREDENTIALS_UNUSABLE']);
    expect((await machine.snapshot()).accounts).toEqual([
      { service: 'strava', account: ACCOUNT, credential_type: 'rawCurl' },
    ]);
    expect(machine.logger.lines.join('\n')).toContain('The stand-in cannot ask whether an account works.');
  });

  it.each([
    [{ service: 'aws', account: '' }, 400, 'BAD_REQUEST'],
    [{ service: 'aws', account: '', values: { 'access-key-id': AWS_KEY_ID }, bundle: {} }, 400, 'BAD_REQUEST'],
    [{ service: 'aws', account: '', values: { 'access-key-id': AWS_KEY_ID } }, 400, 'BAD_REQUEST'],
    [
      { service: 'aws', account: '', values: { 'access-key-id': AWS_KEY_ID, 'secret-access-key': '  ' } },
      400,
      'BAD_REQUEST',
    ],
    [
      {
        service: 'aws',
        account: '',
        values: { 'access-key-id': AWS_KEY_ID, 'secret-access-key': AWS_SECRET, token: 'x' },
      },
      400,
      'BAD_REQUEST',
    ],
    [
      { service: 'aws', account: '', values: { 'access-key-id': AWS_KEY_ID, 'secret-access-key': 7 } },
      400,
      'BAD_REQUEST',
    ],
    [{ service: 'nope', account: '', values: { token: 'x' } }, 404, 'UNKNOWN_SERVICE'],
  ])('refuses %j with %i %s', async (body, status, code) => {
    const machine = await startOperatedMachine();

    const answer = await machine.operate('credentials/add', body);

    expect([answer.status, codeOf(answer)]).toEqual([status, code]);
    expect((await machine.snapshot()).accounts).toEqual([]);
  });
});

describe('credentials/add with a bundle', () => {
  /** One account of a service in a store of its own, under a key made for it, as a sign-in elsewhere hands it over. */
  async function makeBundle(serviceName: string, account: string, token: string) {
    const directory = makeTemporaryDirectory();
    const key = generateKey();
    await storeBearerToken(directory, key, serviceName, account, token);
    return {
      store: readFileSync(join(directory, 'credentials.json.enc')).toString('base64'),
      data_format_version: readFileSync(join(directory, 'data-format-version')).toString('base64'),
      key,
    };
  }

  const isBundleScratchName = (name: string): boolean => name.startsWith('bundle.');

  it('merges the account into a store that holds another under the machine’s key, and both are there afterwards', async () => {
    const machine = await startOperatedMachine();
    const machineKey = readMachineKey(machine.layout);
    await storeBearerToken(machine.layout.latchkeyDirectory, machineKey, 'slack', OTHER_ACCOUNT, 'kept-token-30981');
    const body = {
      service: 'slack',
      account: ACCOUNT,
      bundle: await makeBundle('slack', ACCOUNT, 'arrived-token-66204'),
    };

    const first = await machine.operate('credentials/add', body);
    const second = await machine.operate('credentials/add', body);

    expect(first.status).toBe(200);
    expect(second).toEqual(first);
    expect(await listStoredAccounts(machine.layout.latchkeyDirectory, machineKey, 'slack')).toEqual([
      ACCOUNT,
      OTHER_ACCOUNT,
    ]);
    // Both are under the machine's key: its store, decrypted with that key, holds both tokens.
    const store = new EncryptedStorage(machineKey).readFile(
      join(machine.layout.latchkeyDirectory, 'credentials.json.enc')
    );
    expect(store).toContain('kept-token-30981');
    expect(store).toContain('arrived-token-66204');
    expect(readdirSync(machine.layout.configuration.runtimeDirectory).filter(isBundleScratchName)).toEqual([]);
    expect(machine.logger.lines.join('\n')).not.toContain(body.bundle.key);
  });

  it('creates the store of a machine that has none', async () => {
    const machine = await startOperatedMachine();

    const answer = await machine.operate('credentials/add', {
      service: 'github',
      account: '',
      bundle: await makeBundle('github', '', 'first-token-18844'),
    });

    expect(answer.status).toBe(200);
    expect((answer.body as { snapshot: MachineSnapshot }).snapshot.accounts).toEqual([
      { service: 'github', account: '', credential_type: 'rawCurl' },
    ]);
  });

  it('says a bundle is unreadable when its key does not open it, or it holds no such account', async () => {
    const machine = await startOperatedMachine();
    const bundle = await makeBundle('slack', ACCOUNT, 'token-90155');

    const wrongKey = await machine.operate('credentials/add', {
      service: 'slack',
      account: ACCOUNT,
      bundle: { ...bundle, key: generateKey() },
    });
    const otherAccount = await machine.operate('credentials/add', { service: 'slack', account: OTHER_ACCOUNT, bundle });
    const otherService = await machine.operate('credentials/add', { service: 'github', account: ACCOUNT, bundle });

    for (const answer of [wrongKey, otherAccount, otherService]) {
      expect([answer.status, codeOf(answer)]).toEqual([422, 'BUNDLE_UNREADABLE']);
    }
    expect((await machine.snapshot()).accounts).toEqual([]);
    // What each bundle was unpacked into is gone, though no merge was made out of it.
    expect(readdirSync(machine.layout.configuration.runtimeDirectory).filter(isBundleScratchName)).toEqual([]);
  });

  it('refuses a bundle that is not what a bundle is', async () => {
    const machine = await startOperatedMachine();
    const bundle = await makeBundle('slack', ACCOUNT, 'token-22718');

    const notBase64 = await machine.operate('credentials/add', {
      service: 'slack',
      account: ACCOUNT,
      bundle: { ...bundle, store: 'not base64!' },
    });
    const withoutKey = await machine.operate('credentials/add', {
      service: 'slack',
      account: ACCOUNT,
      bundle: { store: bundle.store, data_format_version: bundle.data_format_version },
    });

    expect([notBase64.status, codeOf(notBase64)]).toEqual([400, 'BAD_REQUEST']);
    expect([withoutKey.status, codeOf(withoutKey)]).toEqual([400, 'BAD_REQUEST']);
  });
});

describe('credentials/clear', () => {
  it('clears the credential and removes the account’s grants in each scope of the service', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writePolicyFile(
          layout,
          policyHoldingGrants([
            ['github-rest-api', ACCOUNT, ['github-read-all']],
            ['github-git', ACCOUNT, ['any']],
            ['github-rest-api', OTHER_ACCOUNT, ['github-read-all']],
          ])
        );
      },
    });
    await storeAccount(machine, 'github', ACCOUNT);
    await storeAccount(machine, 'github', OTHER_ACCOUNT);
    const body = { service: 'github', account: ACCOUNT };

    const first = await machine.operate('credentials/clear', body);
    const second = await machine.operate('credentials/clear', body);

    expect(first.status).toBe(200);
    expect(second).toEqual(first);
    const snapshot = (first.body as { snapshot: MachineSnapshot }).snapshot;
    expect(snapshot.accounts).toEqual([{ service: 'github', account: OTHER_ACCOUNT, credential_type: 'rawCurl' }]);
    expect(snapshot.grants).toEqual([
      { scope: 'github-rest-api', account: OTHER_ACCOUNT, permissions: ['github-read-all'] },
    ]);
  });

  it('removes the grants of an account that is not stored, and succeeds', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writePolicyFile(layout, policyHoldingGrants([['slack-api', ACCOUNT, ['slack-read-all']]]));
      },
    });

    const answer = await machine.operate('credentials/clear', { service: 'slack', account: ACCOUNT });

    expect(answer.status).toBe(200);
    expect((answer.body as { snapshot: MachineSnapshot }).snapshot.grants).toEqual([]);
  });

  it('removes a registered service with its last account, and answers the same when it is delivered again', async () => {
    const machine = await startOperatedMachine();
    await machine.operate('services/register', { domain: 'api.example.com', scheme: 'https' });
    await storeAccount(machine, CUSTOM_SERVICE, ACCOUNT);
    await storeAccount(machine, CUSTOM_SERVICE, OTHER_ACCOUNT);
    await machine.operate('policy/grant', { scope: CUSTOM_SERVICE, account: ACCOUNT, permissions: ['any'] });
    await machine.operate('policy/grant', { scope: CUSTOM_SERVICE, account: OTHER_ACCOUNT, permissions: ['any'] });

    const notLast = await machine.operate('credentials/clear', { service: CUSTOM_SERVICE, account: OTHER_ACCOUNT });
    expect(Object.keys(readConfigFile(machine.layout).registeredServices)).toContain(CUSTOM_SERVICE);

    const last = await machine.operate('credentials/clear', { service: CUSTOM_SERVICE, account: ACCOUNT });
    const lastAgain = await machine.operate('credentials/clear', { service: CUSTOM_SERVICE, account: ACCOUNT });

    expect([notLast.status, last.status]).toEqual([200, 200]);
    expect(lastAgain).toEqual(last);
    expect(Object.keys(readConfigFile(machine.layout).registeredServices)).not.toContain(CUSTOM_SERVICE);
    expect((last.body as { snapshot: MachineSnapshot }).snapshot).toMatchObject({ accounts: [], grants: [] });
    expect((await readCatalog(machine)).services.map((service) => service.name)).not.toContain(CUSTOM_SERVICE);
  });

  it('refuses a service the machine does not have, and a policy it cannot write, with the account left stored', async () => {
    const machine = await startOperatedMachine();
    writeMachineFile(machine.layout, 'permissions-format-version', '1\n');
    await storeAccount(machine, 'slack', ACCOUNT);

    const unknown = await machine.operate('credentials/clear', { service: 'nope', account: ACCOUNT });
    const oldPolicy = await machine.operate('credentials/clear', { service: 'slack', account: ACCOUNT });

    expect([unknown.status, codeOf(unknown)]).toEqual([404, 'UNKNOWN_SERVICE']);
    expect([oldPolicy.status, codeOf(oldPolicy)]).toEqual([409, 'POLICY_FORMAT_OLD']);
    expect((await machine.snapshot()).accounts).toEqual([
      { service: 'slack', account: ACCOUNT, credential_type: 'rawCurl' },
    ]);
  });
});

describe('credentials/check', () => {
  it.each([
    [200, 'VALID'],
    [401, 'INVALID'],
  ])('answers each stored account of the service as the service answers %i: %s', async (curlStatusCode, expected) => {
    const machine = await startOperatedMachine({ curlStatusCode });
    await storeAccount(machine, 'github', OTHER_ACCOUNT);
    await storeAccount(machine, 'github', ACCOUNT);
    await storeAccount(machine, 'slack', ACCOUNT);

    const answer = await machine.operate('credentials/check', { service: 'github' });

    expect(answer).toEqual({
      status: 200,
      body: {
        accounts: [
          { account: ACCOUNT, status: expected },
          { account: OTHER_ACCOUNT, status: expected },
        ],
      },
    });
  });

  it('answers each stored account as unknown when the check itself fails', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        installStandInPlugin(layout.latchkeyDirectory, 'strava', 'Strava', { isCheckBroken: true });
      },
    });
    await storeAccount(machine, 'strava', ACCOUNT);

    const answer = await machine.operate('credentials/check', { service: 'strava' });

    expect(answer).toEqual({ status: 200, body: { accounts: [{ account: ACCOUNT, status: 'UNKNOWN' }] } });
    expect(machine.logger.lines.join('\n')).toContain('The stand-in cannot ask whether an account works.');
  });

  it('answers an account latchkey cannot check as unknown, and a service with no account as none', async () => {
    const machine = await startOperatedMachine();
    await machine.operate('services/register', { domain: 'api.example.com', scheme: 'https' });
    await storeAccount(machine, CUSTOM_SERVICE, '');

    const unchecked = await machine.operate('credentials/check', { service: CUSTOM_SERVICE });
    const none = await machine.operate('credentials/check', { service: 'slack' });
    const unknown = await machine.operate('credentials/check', { service: 'nope' });

    expect(unchecked.body).toEqual({ accounts: [{ account: '', status: 'UNKNOWN' }] });
    expect(none.body).toEqual({ accounts: [] });
    expect([unknown.status, codeOf(unknown)]).toEqual([404, 'UNKNOWN_SERVICE']);
  });
});

describe('a check that outlasts the time one may take', () => {
  interface OperatedHost {
    readonly host: OperationHost;
    readonly operate: SendOperation;
  }

  /**
   * The operations of a doorway whose check waits a fifth of a second, over
   * a service that takes two to say that an account works: an operation that
   * waited for the service would answer that it does.
   */
  async function operateOverSlowService(): Promise<OperatedHost> {
    const curlPath = writeStandInCurl(200, 2);
    const host = makeOperationHost({
      credentialCheckTimeoutMilliseconds: 200,
      latchkeyVariables: (directory, key) => ({
        LATCHKEY_DIRECTORY: directory,
        LATCHKEY_ENCRYPTION_KEY: key,
        LATCHKEY_DISABLE_COUNTING: '1',
        LATCHKEY_CURL: curlPath,
      }),
    });
    return { host, operate: await serveOperations(host) };
  }

  it('answers each account of credentials/check as unknown', async () => {
    const { host, operate } = await operateOverSlowService();
    await storeBearerToken(host.latchkeyDirectory, host.readEncryptionKey() ?? '', 'github', ACCOUNT, 'token-60127');

    const answer = await operate('credentials/check', { service: 'github' });

    expect(answer).toEqual({ status: 200, body: { accounts: [{ account: ACCOUNT, status: 'UNKNOWN' }] } });
  });

  it('answers credentials/add that the account is unusable, and leaves its credential stored', async () => {
    const { operate } = await operateOverSlowService();

    const answer = await operate('credentials/add', {
      service: 'slack',
      account: ACCOUNT,
      values: { token: 'xoxb-33906' },
    });

    expect([answer.status, codeOf(answer)]).toEqual([422, 'CREDENTIALS_UNUSABLE']);
    expect(((await operate('snapshot')).body as MachineSnapshot).accounts).toEqual([
      { service: 'slack', account: ACCOUNT, credential_type: 'rawCurl' },
    ]);
  });
});

describe('what latchkey says of a service', () => {
  /** A store whose every command exits without an error, having printed `output`. */
  class StoreThatPrints extends MachineStore {
    private readonly output: string;

    constructor(host: OperationHost, output: string) {
      super(host);
      this.output = output;
    }

    override run(): Promise<CliResult> {
      return Promise.resolve({ exitCode: 0, stdout: this.output, stderr: '' });
    }
  }

  it.each(['', 'Loading plugins\n{"authOptions":["set"]}', '<html>', '[]'])(
    'is nothing when the command prints %j, which is not what latchkey prints',
    async (output) => {
      const store = new StoreThatPrints(makeOperationHost(), output);

      expect(await store.describeService('slack', { isOffline: false })).toBeNull();
    }
  );

  it('is read from the JSON object the command prints', async () => {
    const store = new StoreThatPrints(
      makeOperationHost(),
      '{"authOptions":["set"],"credentials":{"":{"credentialStatus":"valid"}}}'
    );

    expect(await store.describeService('slack', { isOffline: false })).toMatchObject({
      authOptions: ['set'],
      accounts: [{ account: '', credentialStatus: 'valid' }],
    });
  });
});

describe('services/register', () => {
  it('registers the service in the machine’s config, beside what this package keeps there', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writeMachineFile(
          layout,
          'config.json',
          JSON.stringify({
            browser: { kept: true },
            registeredServices: { 'my-gitlab': { baseApiUrl: 'https://gitlab.internal/' } },
          })
        );
      },
    });
    const body = { domain: 'API.example.com', scheme: 'https', header: 'X-Api-Key: {token}' };

    const first = await machine.operate('services/register', body);
    const second = await machine.operate('services/register', body);

    expect(first.status).toBe(200);
    expect((first.body as { service: string }).service).toBe(CUSTOM_SERVICE);
    expect(second).toEqual(first);
    const config = JSON.parse(
      readFileSync(join(machine.layout.latchkeyDirectory, 'config.json'), 'utf-8')
    ) as JsonObject;
    expect(config).toEqual({
      browser: { kept: true },
      settings: { hideBuiltinServices: ['notion', 'google-chat'] },
      registeredServices: {
        'my-gitlab': { baseApiUrl: 'https://gitlab.internal/' },
        'claude-ai': expect.objectContaining({ baseApiUrl: 'https://claude.ai/' }) as JsonObject,
        [CUSTOM_SERVICE]: { baseApiUrl: 'https://api.example.com/', mindsCredentialHeader: 'X-Api-Key: {token}' },
      },
    });
    expect(
      await runLatchkey(machine.layout.latchkeyDirectory, readMachineKey(machine.layout), ['services', 'list'])
    ).toMatchObject({
      stdout: expect.stringContaining(`"${CUSTOM_SERVICE}"`) as string,
    });
  });

  it('answers the registration the machine has to a request that describes the service another way', async () => {
    const machine = await startOperatedMachine();
    await machine.operate('services/register', {
      domain: 'api.example.com',
      scheme: 'https',
      header: 'X-Api-Key: {token}',
    });

    const answer = await machine.operate('services/register', { domain: 'api.example.com', scheme: 'https' });
    const sameWithDefaultHeader = await machine.operate('services/register', {
      domain: 'other.example.com',
      scheme: 'http',
    });
    const sameAgain = await machine.operate('services/register', {
      domain: 'other.example.com',
      scheme: 'http',
      header: 'Authorization: Bearer {token}',
    });

    expect(answer.status).toBe(409);
    expect(answer.body).toEqual({
      code: 'SERVICE_EXISTS',
      error: expect.any(String) as string,
      detail: null,
      service: CUSTOM_SERVICE,
      registration: { origin: 'https://api.example.com', login: null, credential_header: 'X-Api-Key: {token}' },
    });
    expect([sameWithDefaultHeader.status, sameAgain.status]).toEqual([200, 200]);
  });

  it.each([
    [{ domain: 'a_b.com', scheme: 'https' }, 422, 'INVALID_DOMAIN'],
    [{ domain: 'https://example.com', scheme: 'https' }, 422, 'INVALID_DOMAIN'],
    [{ domain: 'latchkey-self.invalid', scheme: 'https' }, 422, 'INVALID_DOMAIN'],
    [{ domain: 'example.com', scheme: 'ftp' }, 400, 'BAD_REQUEST'],
    [{ domain: 'example.com' }, 400, 'BAD_REQUEST'],
    [{ domain: 'example.com', scheme: 'https', header: 'Host: {token}' }, 400, 'BAD_REQUEST'],
    [
      {
        domain: 'example.com',
        scheme: 'https',
        header: 'X-Api-Key: {token}',
        login: { url: 'https://example.com/login', flow: 'cookie-capture', flow_params: { cookieKeys: ['s'] } },
      },
      400,
      'BAD_REQUEST',
    ],
    [
      {
        domain: 'example.com',
        scheme: 'https',
        login: { url: 'https://evil.test/login', flow: 'cookie-capture', flow_params: { cookieKeys: ['s'] } },
      },
      400,
      'BAD_REQUEST',
    ],
    [
      { domain: 'example.com', scheme: 'https', login: { url: 'https://example.com/login', flow: 'password' } },
      400,
      'BAD_REQUEST',
    ],
    [
      { domain: 'example.com', scheme: 'https', login: { url: 'https://example.com/login', flow: 'mcp' } },
      400,
      'BAD_REQUEST',
    ],
  ])('refuses %j with %i %s, and registers nothing', async (body, status, code) => {
    const machine = await startOperatedMachine();
    const configPath = join(machine.layout.latchkeyDirectory, 'config.json');
    const configBefore = readFileSync(configPath, 'utf-8');

    const answer = await machine.operate('services/register', body);

    expect([answer.status, codeOf(answer)]).toEqual([status, code]);
    expect(readFileSync(configPath, 'utf-8')).toBe(configBefore);
  });

  it('registers a browser sign-in as it was described', async () => {
    const machine = await startOperatedMachine();
    const login = {
      url: 'https://example.com/login',
      flow: 'cookie-capture',
      flow_params: { cookieKeys: ['session'] },
    };

    const answer = await machine.operate('services/register', { domain: 'example.com', scheme: 'https', login });

    expect(answer.status).toBe(200);
    expect(readConfigFile(machine.layout).registeredServices['custom_https_example_com']).toEqual({
      baseApiUrl: 'https://example.com/',
      loginUrl: 'https://example.com/login',
      loginFlow: { name: 'cookie-capture', params: { cookieKeys: ['session'] } },
    });
  });
});

describe('services/remove', () => {
  it('removes a registered service that no account is stored for, and one that is already gone', async () => {
    const machine = await startOperatedMachine();
    await machine.operate('services/register', { domain: 'api.example.com', scheme: 'https' });

    const first = await machine.operate('services/remove', { service: CUSTOM_SERVICE });
    const second = await machine.operate('services/remove', { service: CUSTOM_SERVICE });

    expect(first.status).toBe(200);
    expect(second).toEqual(first);
    expect(Object.keys(readConfigFile(machine.layout).registeredServices)).toEqual(['claude-ai']);
  });

  it('refuses one an account is stored for, a service the machine did not register, and one it does not have', async () => {
    const machine = await startOperatedMachine();
    await machine.operate('services/register', { domain: 'api.example.com', scheme: 'https' });
    await storeAccount(machine, CUSTOM_SERVICE, '');

    const inUse = await machine.operate('services/remove', { service: CUSTOM_SERVICE });
    const builtIn = await machine.operate('services/remove', { service: 'slack' });
    const unknown = await machine.operate('services/remove', { service: 'nope' });

    expect([inUse.status, codeOf(inUse)]).toEqual([409, 'SERVICE_IN_USE']);
    expect([builtIn.status, codeOf(builtIn)]).toEqual([404, 'UNKNOWN_SERVICE']);
    expect([unknown.status, codeOf(unknown)]).toEqual([404, 'UNKNOWN_SERVICE']);
    expect(Object.keys(readConfigFile(machine.layout).registeredServices)).toContain(CUSTOM_SERVICE);
  });
});

describe('the devices operations', () => {
  const record = {
    device_id: 'host-3f9c',
    hostname: 'laptop.local',
    port: 40_172,
    gateway_password: 'desktop-password-40172',
    permissions_override: 'desktop-token-77310',
  };

  it('write a desktop’s record where the document writes it, and answer each desktop without its secrets', async () => {
    const machine = await startOperatedMachine();
    const devicesDirectory = machine.layout.configuration.devicesDirectory;

    const announced = await machine.operate('devices/announce', record);
    await sendDocument(machine.layout, 'announce-device', {
      device_id: 'host-older',
      device_record_json: JSON.stringify({ ...record, device_id: 'host-older', hostname: 'desk.local' }),
    });
    const longAgo = new Date('2020-01-01T00:00:00.000Z');
    utimesSync(join(devicesDirectory, 'host-older.json'), longAgo, longAgo);
    writeFileSync(join(devicesDirectory, 'not-a-record.json'), '{"device_id":"someone-else"}');
    const listed = await machine.operate('devices');

    expect(announced).toEqual({ status: 200, body: { snapshot: await machine.snapshot() } });
    expect(JSON.parse(readFileSync(join(devicesDirectory, 'host-3f9c.json'), 'utf-8'))).toEqual(record);
    expect(statSync(join(devicesDirectory, 'host-3f9c.json')).mode & 0o777).toBe(0o600);
    expect(listed).toEqual({
      status: 200,
      body: {
        devices: [
          { device_id: 'host-3f9c', hostname: 'laptop.local', last_seen_at: expect.any(String) as string },
          { device_id: 'host-older', hostname: 'desk.local', last_seen_at: '2020-01-01T00:00:00.000Z' },
        ],
      },
    });
    expect(JSON.stringify(listed.body)).not.toContain('desktop-password');
  });

  it('refresh a record that did not change, so that it says the desktop was heard from now', async () => {
    const machine = await startOperatedMachine();
    await machine.operate('devices/announce', record);
    const recordPath = join(machine.layout.configuration.devicesDirectory, 'host-3f9c.json');
    const longAgo = new Date('2020-01-01T00:00:00Z');
    utimesSync(recordPath, longAgo, longAgo);

    await machine.operate('devices/announce', record);

    expect(statSync(recordPath).mtime.getTime()).toBeGreaterThan(longAgo.getTime());
  });

  it('take an announcement on a machine whose store cannot be read, with no snapshot to answer', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writeMachineFile(layout, 'machine_encryption_key', `${generateKey()}\n`);
        writeMachineFile(layout, 'credentials.json.enc', 'a store under some other key');
      },
    });

    const answer = await machine.operate('devices/announce', record);

    expect(answer).toEqual({ status: 200, body: { snapshot: null } });
    expect(existsSync(join(machine.layout.configuration.devicesDirectory, 'host-3f9c.json'))).toBe(true);
  });

  it('take an announcement on a machine whose policy cannot be read as one, with no snapshot to answer', async () => {
    const machine = await startOperatedMachine();
    writeMachineFile(machine.layout, 'permissions.json', '{ not a policy');

    const answer = await machine.operate('devices/announce', record);

    expect(answer).toEqual({ status: 200, body: { snapshot: null } });
    expect(existsSync(join(machine.layout.configuration.devicesDirectory, 'host-3f9c.json'))).toBe(true);
  });

  it.each([
    { ...record, device_id: '../escape' },
    { ...record, device_id: 'd'.repeat(129) },
    { ...record, port: '40172' },
    { ...record, port: 0 },
    { ...record, gateway_password: '' },
    { device_id: 'host-3f9c' },
  ])('refuse the announcement %j', async (body) => {
    const machine = await startOperatedMachine();

    const answer = await machine.operate('devices/announce', body);

    expect([answer.status, codeOf(answer)]).toEqual([400, 'BAD_REQUEST']);
    expect(readdirSync(machine.layout.configuration.devicesDirectory)).toEqual([]);
  });
});

describe('every operation', () => {
  const post = (machine: StartedMachine, path: string, body: string) =>
    requestOverSocket(machine.layout.configuration.ownerSocketPath, {
      method: 'POST',
      path: `/doorway/v1/${path}`,
      body,
    });

  it('refuses a body above the limit, one that is not JSON, and one that is no object', async () => {
    const machine = await startOperatedMachine();
    const tooLarge = JSON.stringify({ service: 'slack', account: 'a'.repeat(OPERATION_BODY_LIMIT_BYTES) });

    const answers = [
      await post(machine, 'policy/revoke', tooLarge),
      await post(machine, 'policy/revoke', '{ not json'),
      await post(machine, 'policy/revoke', '["slack"]'),
      await post(machine, 'policy/revoke', ''),
    ];

    for (const answer of answers) {
      expect(answer.status).toBe(400);
      expect(JSON.parse(answer.body)).toEqual({
        code: 'BAD_REQUEST',
        error: expect.any(String) as string,
        detail: null,
      });
    }
  });

  it('takes a body just under the limit', async () => {
    const machine = await startOperatedMachine();
    const padding = 'a'.repeat(OPERATION_BODY_LIMIT_BYTES - 100);

    const answer = await post(machine, 'policy/revoke', JSON.stringify({ service: 'slack', account: padding }));

    expect(answer.status).toBe(200);
  });

  it('is refused when it is sent with the other method', async () => {
    const machine = await startOperatedMachine();
    const socketPath = machine.layout.configuration.ownerSocketPath;

    const postedRead = await requestOverSocket(socketPath, {
      method: 'POST',
      path: '/doorway/v1/snapshot',
      body: '{}',
    });
    const gottenWrite = await requestOverSocket(socketPath, { method: 'GET', path: '/doorway/v1/policy/grant' });

    expect([postedRead.status, gottenWrite.status]).toEqual([400, 400]);
    expect(JSON.parse(postedRead.body)).toMatchObject({ code: 'BAD_REQUEST', detail: null });
  });

  it('that the doorway does not have answers that there is none', async () => {
    const machine = await startOperatedMachine();

    const answer = await machine.operate('policy/replace', { service: 'slack', route: ['self'] });

    expect(answer).toEqual({
      status: 404,
      body: { code: 'NOT_FOUND', error: expect.any(String) as string, detail: null },
    });
  });

  it.each<{ path: string; body: JsonObject }>([
    { path: 'services/register', body: { domain: 'api.example.com', scheme: 'https' } },
    {
      path: 'policy/toggle',
      body: { scope: 'slack-api', account: ACCOUNT, permission: 'slack-chat-read', is_enabled: true },
    },
    { path: 'policy/revoke', body: { service: 'slack', account: ACCOUNT } },
    { path: 'policy/route', body: { service: 'slack', route: ['host-3f9c', 'self'] } },
    { path: 'credentials/clear', body: { service: CUSTOM_SERVICE, account: ACCOUNT } },
  ])('refuses $path, and writes nothing, once the machine’s key no longer opens its store', async ({ path, body }) => {
    // A grant of a service that is no longer registered, which clearing its account removes with no command run.
    const unregistered = buildAccountGrant(CUSTOM_SERVICE, ACCOUNT, ['any'], {
      properties: { domain: { const: 'api.example.com' } },
      required: ['domain'],
    });
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        const held = policyHoldingGrants([['slack-api', ACCOUNT, ['slack-read-all']]]);
        writePolicyFile(layout, {
          rules: [...(held['rules'] as JsonObject[]), { [unregistered.ruleKey]: unregistered.permissions }],
          schemas: { ...(held['schemas'] as JsonObject), ...unregistered.schemas },
        });
      },
    });
    // The doorway keeps the catalog it builds here, so the operation is not refused for the lack of one.
    expect((await machine.snapshot()).grants.map((grant) => grant.scope)).toEqual(['slack-api', CUSTOM_SERVICE]);
    writeMachineFile(machine.layout, 'credentials.json.enc', 'a store under some other key');
    const readWritableFiles = (): readonly (string | null)[] =>
      ['permissions.json', 'proxyRules.json', 'config.json'].map((name) => {
        const filePath = join(machine.layout.latchkeyDirectory, name);
        return existsSync(filePath) ? readFileSync(filePath, 'utf-8') : null;
      });
    const filesBefore = readWritableFiles();

    const answer = await machine.operate(path, body);

    expect([answer.status, codeOf(answer)]).toEqual([503, 'STORE_UNAVAILABLE']);
    expect(readWritableFiles()).toEqual(filesBefore);
  });
});

describe('two writes sent at once', () => {
  /** Resolves with `value`, having noted in `finished` that `name` was answered. */
  async function noting<T>(finished: string[], name: string, value: Promise<T>): Promise<T> {
    const answered = await value;
    finished.push(name);
    return answered;
  }

  it('are carried out one after the other in the order they arrived, while a read is answered at once', async () => {
    // Operations of the test's own, the first of which holds its turn for as long as the test has it.
    const started: string[] = [];
    let tellFirstStarted = (): void => undefined;
    const firstStarted = new Promise<void>((resolve) => {
      tellFirstStarted = resolve;
    });
    let letFirstEnd = (): void => undefined;
    const firstMayEnd = new Promise<void>((resolve) => {
      letFirstEnd = resolve;
    });
    const send = await serveOwnerRoute(
      createOperationsRoute(
        [
          {
            name: 'policy.grant',
            method: 'POST',
            turn: 'WHOLE',
            handle: async () => {
              started.push('first write');
              tellFirstStarted();
              await firstMayEnd;
              return {};
            },
          },
          {
            name: 'policy.revoke',
            method: 'POST',
            turn: 'WHOLE',
            handle: () => {
              started.push('second write');
              return Promise.resolve({});
            },
          },
          { name: 'snapshot', method: 'GET', turn: 'NONE', handle: () => Promise.resolve({}) },
        ],
        () => machinePolicyLocation(makeTemporaryDirectory()),
        new SerialQueue(),
        createRecordingLogger()
      )
    );
    const finished: string[] = [];

    const first = noting(finished, 'first write', send('policy/grant', {}));
    await firstStarted;
    const second = noting(finished, 'second write', send('policy/revoke', {}));
    const read = await noting(finished, 'read', send('snapshot'));
    const startedBeforeFirstEnded = [...started];
    letFirstEnd();
    const answers = await Promise.all([first, second]);

    expect([read.status, ...answers.map((answer) => answer.status)]).toEqual([200, 200, 200]);
    expect(startedBeforeFirstEnded).toEqual(['first write']);
    expect(started).toEqual(['first write', 'second write']);
    expect(finished).toEqual(['read', 'first write', 'second write']);
  });

  it('do not wait for an account to be checked: a grant and a revoke sent meanwhile are answered first', async () => {
    const gatePath = join(makeTemporaryDirectory(), 'the-service-answers');
    const machine = await startOperatedMachine({ curlGatePath: gatePath });
    const finished: string[] = [];

    const adding = noting(
      finished,
      'add',
      machine.operate('credentials/add', { service: 'slack', account: ACCOUNT, values: { token: 'xoxb-48213' } })
    );
    await new Promise((resolve) => setTimeout(resolve, 100));
    // The grant is of the account the add stores, so it is refused unless the add's turn came first.
    const granting = noting(
      finished,
      'grant',
      machine.operate('policy/grant', { scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] })
    );
    const revoking = noting(
      finished,
      'revoke',
      machine.operate('policy/revoke', { service: 'slack', account: ACCOUNT })
    );
    const [granted, revoked] = await Promise.all([granting, revoking]);
    writeFileSync(gatePath, '');
    const added = await adding;

    expect([added.status, granted.status, revoked.status]).toEqual([200, 200, 200]);
    expect(finished).toEqual(['grant', 'revoke', 'add']);
    expect((granted.body as { snapshot: MachineSnapshot }).snapshot.grants).toHaveLength(1);
    expect((revoked.body as { snapshot: MachineSnapshot }).snapshot.grants).toEqual([]);
    expect((added.body as { snapshot: MachineSnapshot }).snapshot).toMatchObject({
      accounts: [{ service: 'slack', account: ACCOUNT }],
      grants: [],
    });
  });

  it('take turns with the documents', async () => {
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        installStandInPlugin(layout.latchkeyDirectory, 'strava', 'Strava');
      },
    });
    await storeAccount(machine, 'slack', ACCOUNT);
    const fingerprintBeforeGrant = readPolicyFingerprint(machine.layout.latchkeyDirectory);
    const finished: string[] = [];

    // The operation runs latchkey commands in its turn, so it is held in the middle of it when the document arrives.
    const release = holdLatchkeyCommands(machine.layout.latchkeyDirectory, 'strava');
    const granting = noting(
      finished,
      'operation',
      machine.operate('policy/grant', { scope: 'slack-api', account: ACCOUNT, permissions: ['slack-read-all'] })
    );
    const reading = noting(finished, 'document', sendDocument(machine.layout, 'read-state', {}));
    // Long enough for a document with turns of its own to be answered.
    await new Promise((resolve) => setTimeout(resolve, 300));
    const finishedWhileHeld = [...finished];
    release();
    const [granted, read] = await Promise.all([granting, reading]);

    expect(finishedWhileHeld).toEqual([]);
    expect(granted.status).toBe(200);
    expect(finished).toEqual(['operation', 'document']);
    // The document read the policy the grant left: a machine's own policy is answered by its fingerprint alone.
    expect(read.answers.get('POLICY_FINGERPRINT')).toBe(readPolicyFingerprint(machine.layout.latchkeyDirectory));
    expect(read.answers.get('POLICY_FINGERPRINT')).not.toBe(fingerprintBeforeGrant);
  });
});

describe('the agent listener of a machine', () => {
  it('serves no operation, whatever a request’s method', async () => {
    // A policy that allows everything, so that an answer of 404 says there is no route and not that one was refused.
    const machine = await startOperatedMachine({
      prepare: (layout) => {
        writePolicyFile(layout, { rules: [{ any: ['any'] }] });
      },
    });
    const provisioned = await sendDocument(machine.layout, 'apply-state', {
      listen_password: 'machine-password-83617',
      gateway_listen_host: '127.0.0.1',
      restart_gateway: '1',
    });
    expect(provisioned.outcome).toBe('MNGR_LATCHKEY_OUTCOME=DONE');
    const status = (await machine.operate('status')).body as DoorwayStatus;
    expect(status.agent_listener).toEqual({ state: 'SERVING', reason: null });
    const agentPort = machine.doorway.agentListenerAddress()?.port ?? 0;
    mkdirSync(machine.layout.configuration.devicesDirectory, { recursive: true });

    for (const path of [...OPERATION_NAMES.map((name) => name.replaceAll('.', '/')), 'requests/follow', 'status']) {
      for (const method of ['GET', 'POST']) {
        const answer = await requestOverTcp('127.0.0.1', agentPort, {
          method,
          path: `/doorway/v1/${path}`,
          headers: { 'X-Latchkey-Gateway-Password': 'machine-password-83617' },
          body: method === 'POST' ? '{}' : undefined,
        });
        expect(answer.status, `${method} ${path}`).toBe(404);
      }
    }
    expect(readdirSync(machine.layout.configuration.devicesDirectory)).toEqual([]);
  });
});
