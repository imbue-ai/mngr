import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

import { describe, expect, it } from 'vitest';

import { buildAccountGrant } from '../src/policy/accountScopes.js';
import {
  listDesktopEgressGrants,
  parseDesktopEgressRules,
  resolveDesktopEgressRoutes,
  DesktopEgressError,
} from '../src/policy/desktopEgress.js';
import type { JsonObject } from '../src/policy/json.js';
import { listOwnPermissions } from '../src/policy/ownPermissions.js';
import {
  listRules,
  PolicyFileError,
  readPolicy,
  readPolicyFormat,
  withoutRules,
  withRule,
  writePolicy,
  type PolicyLocation,
} from '../src/policy/policyFile.js';
import { makeTemporaryDirectory } from './support.js';

function makeLocation(): PolicyLocation {
  const directory = join(makeTemporaryDirectory(), 'host');
  mkdirSync(directory);
  return {
    permissionsPath: join(directory, 'permissions.json'),
    formatVersionPath: join(directory, 'permissions-format-version'),
    rulesPath: join(directory, 'proxyRules.json'),
    formatVersion: 1,
    grantsBeforeSplitPath: null,
    limitedGrantsPath: join(directory, 'limited_grants.json'),
  };
}

function egressSchema(scope: string, deviceId: string): JsonObject {
  return {
    allOf: [
      { $ref: `#/$defs/${scope}` },
      {
        properties: {
          customMetadata: {
            type: 'object',
            properties: { deviceId: { const: deviceId }, account: { type: 'null' } },
            required: ['deviceId'],
          },
        },
        required: ['customMetadata'],
      },
    ],
  };
}

describe('a policy file', () => {
  it('reads as a policy with no rules when it is not there, and is not created by writing that one', () => {
    const location = makeLocation();

    expect(readPolicy(location)).toEqual({ rules: [] });
    expect(writePolicy(location, { rules: [] })).toBe(false);
    expect(existsSync(location.permissionsPath)).toBe(false);
  });

  it('is stamped with the format it is written in when it is written where there was none', () => {
    const location = makeLocation();

    expect(writePolicy(location, { rules: [{ 'slack-api:': ['any'] }] })).toBe(true);

    expect(readFileSync(location.formatVersionPath, 'utf-8')).toBe('1\n');
    expect(readPolicyFormat(location)).toBe('CURRENT');
  });

  it('is left as it is by a write of the policy it holds, whatever its spacing', () => {
    const location = makeLocation();
    const text = '{"schemas":{},"rules":[{"a":["b"]}],"include":["other.json"]}';
    writeFileSync(location.permissionsPath, text);

    expect(writePolicy(location, { rules: [{ a: ['b'] }], include: ['other.json'], schemas: {} })).toBe(false);

    expect(readFileSync(location.permissionsPath, 'utf-8')).toBe(text);
  });

  it.each([
    [null, 'OLD'],
    ['0\n', 'OLD'],
    ['1\n', 'CURRENT'],
    ['2\n', 'NEWER'],
  ] as const)('with the stamp %j is in a format that is %s', (stamp, expected) => {
    const location = makeLocation();
    writeFileSync(location.permissionsPath, '{"rules":[]}');
    if (stamp !== null) {
      writeFileSync(location.formatVersionPath, stamp);
    }

    expect(readPolicyFormat(location)).toBe(expected);
  });

  it('is refused when it or its stamp is not what it should be', () => {
    const location = makeLocation();
    writeFileSync(location.permissionsPath, '[1, 2]');
    writeFileSync(location.formatVersionPath, 'one');

    expect(() => readPolicy(location)).toThrow(PolicyFileError);
    expect(() => readPolicyFormat(location)).toThrow(PolicyFileError);
  });
});

describe('changing the rules of a policy', () => {
  const policy: JsonObject = {
    include: ['kept.json'],
    rules: [{ first: ['a'] }, { hooks: [], schemas: ['x'] }, { second: ['b'] }],
    schemas: { first: { const: 1 } },
  };

  it('lists the rules of the plain shape, and leaves any other entry where it is', () => {
    expect(listRules(policy)).toEqual([
      { index: 0, key: 'first', permissions: ['a'] },
      { index: 2, key: 'second', permissions: ['b'] },
    ]);
  });

  it('puts a rule in the place of the one it replaces, and a new one last, with its schemas beside the others', () => {
    expect(withRule(policy, 'first', ['c'], { added: { const: 2 } })).toEqual({
      include: ['kept.json'],
      rules: [{ first: ['c'] }, { hooks: [], schemas: ['x'] }, { second: ['b'] }],
      schemas: { first: { const: 1 }, added: { const: 2 } },
    });
    expect(withRule(policy, 'third', ['d'], {})).toEqual({
      ...policy,
      rules: [...(policy['rules'] as []), { third: ['d'] }],
    });
  });

  it('takes rules out and leaves their schemas', () => {
    expect(withoutRules(policy, new Set(['first']))).toEqual({
      include: ['kept.json'],
      rules: [{ hooks: [], schemas: ['x'] }, { second: ['b'] }],
      schemas: { first: { const: 1 } },
    });
    expect(withoutRules(policy, new Set(['absent']))).toBe(policy);
  });
});

describe('the permissions of the rule for the gateway’s own routes', () => {
  it('are the ones outside the baseline, granted first and then the ones only defined', () => {
    const policy: JsonObject = {
      rules: [
        {
          'latchkey-self': [
            'latchkey-self-create-permission-request',
            'minds-file-server-read-host-3f9c:/home/me/notes',
            'minds-api-schema-read',
            'minds-workspaces-list',
            'remote-execution-host-3f9c',
          ],
        },
        { 'slack-api:a@b': ['any'] },
      ],
      schemas: {
        'latchkey-self': { properties: {} },
        'latchkey-self-create-permission-request': {},
        'minds-file-server-read-host-3f9c:/home/me/notes': {},
        'minds-file-server-write-host-3f9c:/home/me/old': {},
        'minds-accounts-read': {},
        'minds-workspaces-list': {},
        'slack-api:a@b': {},
        everything: {},
      },
    };

    expect(listOwnPermissions(policy)).toEqual([
      { name: 'minds-file-server-read-host-3f9c:/home/me/notes', isGranted: true, isDefined: true },
      { name: 'minds-workspaces-list', isGranted: true, isDefined: true },
      { name: 'remote-execution-host-3f9c', isGranted: true, isDefined: false },
      { name: 'minds-accounts-read', isGranted: false, isDefined: true },
      { name: 'minds-file-server-write-host-3f9c:/home/me/old', isGranted: false, isDefined: true },
    ]);
  });
});

describe('the rules of where requests leave from', () => {
  it('give each service its route, a service at the machine alone left out', () => {
    const rules = parseDesktopEgressRules(
      '{"slack":["host-3f9c","self"],"github":["self"],"linear":["host-a","host-b"]}'
    );

    expect([...rules.routeByServiceName]).toEqual([
      ['slack', ['host-3f9c', 'self']],
      ['linear', ['host-a', 'host-b']],
    ]);
    expect(rules.legacyEnabledServiceNames).toEqual([]);
  });

  it.each([
    'not json',
    '[]',
    '{"slack":"host"}',
    '{"slack":[]}',
    '{"slack":["self","host-a"]}',
    '{"slack":["a","a"]}',
    '{"slack":["a b"]}',
  ])('are refused as %j', (text) => {
    expect(() => parseDesktopEgressRules(text)).toThrow(DesktopEgressError);
  });

  it('answer a service turned on before routes by the desktops that hold a grant on every scope of it', () => {
    const slack = buildAccountGrant('slack-api', 'a@b', ['any'], null);
    const policy: JsonObject = {
      rules: [
        { 'desktop-egress:host-a:github-rest-api': ['any'] },
        { 'desktop-egress:host-b:github-rest-api': ['any'] },
        { 'desktop-egress:host-b:github-git': ['any'] },
        { 'desktop-egress:host-b:slack-api': ['any'] },
        { [slack.ruleKey]: slack.permissions },
        { 'other-name': ['any'] },
      ],
      schemas: {
        'desktop-egress:host-a:github-rest-api': egressSchema('github-rest-api', 'host-a'),
        'desktop-egress:host-b:github-rest-api': egressSchema('github-rest-api', 'host-b'),
        'desktop-egress:host-b:github-git': egressSchema('github-git', 'host-b'),
        'desktop-egress:host-b:slack-api': egressSchema('slack-api', 'host-b'),
        'other-name': egressSchema('slack-api', 'host-c'),
        ...slack.schemas,
      },
    };
    const grants = listDesktopEgressGrants(policy);
    const scopesByService: Readonly<Record<string, readonly string[]>> = {
      github: ['github-rest-api', 'github-git'],
      slack: ['slack-api'],
      linear: ['linear-api'],
    };

    const routes = resolveDesktopEgressRoutes(
      parseDesktopEgressRules('{"github":true,"slack":true,"linear":true,"gone":true,"sentry":false,"aws":["host-z"]}'),
      grants,
      (serviceName) => scopesByService[serviceName] ?? []
    );

    expect(grants).toEqual([
      { scope: 'github-rest-api', deviceId: 'host-a' },
      { scope: 'github-rest-api', deviceId: 'host-b' },
      { scope: 'github-git', deviceId: 'host-b' },
      { scope: 'slack-api', deviceId: 'host-b' },
    ]);
    expect([...routes]).toEqual([
      ['aws', ['host-z']],
      ['github', ['host-b']],
      ['slack', ['host-b']],
    ]);
  });
});
