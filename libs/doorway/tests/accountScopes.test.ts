import { describe, expect, it } from 'vitest';

import {
  accountScopeKey,
  AccountScopeError,
  buildAccountGrant,
  buildAccountScopeSchema,
  listAccountGrants,
  resolveAccountScope,
  resolvedSchemaNames,
} from '../src/policy/accountScopes.js';
import { buildCustomServiceScopeSchema } from '../src/policy/customServices.js';
import type { JsonObject, JsonValue } from '../src/policy/json.js';
import { loadBundledServices } from '../src/policy/servicesCatalog.js';

describe('the key of a rule for one account', () => {
  it('holds the scope and the account, with the separator last for the unnamed account', () => {
    expect(accountScopeKey('slack-api', 'hynek@imbue-ai')).toBe('slack-api:hynek@imbue-ai');
    expect(accountScopeKey('slack-api', '')).toBe('slack-api:');
  });

  it('is the scope as it is for every scope the bundled catalog lists', () => {
    const scopes = loadBundledServices().flatMap((service) => service.scopes.map((scope) => scope.scope));

    expect(scopes.length).toBeGreaterThan(0);
    expect(scopes.map((scope) => accountScopeKey(scope, 'a@b'))).toEqual(scopes.map((scope) => `${scope}:a@b`));
  });

  it.each([
    [
      ['slack-api:', 'a@b'],
      ['slack-api', ':a@b'],
    ],
    [
      ['slack-api', ''],
      ['slack-api:', ''],
    ],
    [
      ['odd%3Ascope', 'a@b'],
      ['odd:scope', 'a@b'],
    ],
    [
      ['odd%25scope', 'a@b'],
      ['odd%scope', 'a@b'],
    ],
  ] as const)('gives %j and %j two keys', (first, second) => {
    expect(accountScopeKey(first[0], first[1])).not.toBe(accountScopeKey(second[0], second[1]));
  });

  it('escapes every occurrence in a scope', () => {
    expect(accountScopeKey('a:b:c', 'a@b')).toBe('a%3Ab%3Ac:a@b');
    expect(accountScopeKey('a%b%c', 'a@b')).toBe('a%25b%25c:a@b');
  });

  it('gives no two pairs one key, over names made of the separator and its escapes', () => {
    const alphabet = [':', '%', '2', '3', '5', 'A', 'a'];
    let names = [''];
    const allNames = [''];
    for (let length = 1; length < 4; length += 1) {
      names = names.flatMap((name) => alphabet.map((character) => name + character));
      allNames.push(...names);
    }
    const accounts = ['', 'a', ':', '%', '%3A', 'a:b'];

    const keys = allNames.flatMap((scope) => accounts.map((account) => accountScopeKey(scope, account)));

    expect(new Set(keys).size).toBe(allNames.length * accounts.length);
  });
});

describe('the generated schema of a grant', () => {
  it('holds a request to the scope and to the account', () => {
    expect(buildAccountScopeSchema('slack-api', 'hynek@imbue-ai')).toEqual({
      allOf: [
        { $ref: '#/$defs/slack-api' },
        {
          properties: {
            customMetadata: {
              type: 'object',
              properties: { account: { const: 'hynek@imbue-ai' } },
              required: ['account'],
            },
          },
          required: ['customMetadata'],
        },
      ],
    });
  });

  it.each([
    ['slack-api', 'hynek@imbue-ai'],
    ['slack-api', ''],
    ['odd:scope', 'we:ird@example.com'],
  ])('is read back into the scope %s and the account %s', (scope, account) => {
    expect(resolveAccountScope(buildAccountScopeSchema(scope, account))).toEqual({ scope, account });
  });

  const otherShapes: readonly (readonly [string, JsonValue | undefined])[] = [
    ['a plain scope schema', { properties: { domain: { const: 'latchkey-self.invalid' } }, required: ['domain'] }],
    ['a reference with no account', { allOf: [{ $ref: '#/$defs/slack-api' }] }],
    ['an account with no reference', { properties: { customMetadata: { properties: { account: { const: 'a@b' } } } } }],
    [
      'two references',
      {
        allOf: [
          { $ref: '#/$defs/slack-api' },
          { $ref: '#/$defs/github-rest-api' },
          { properties: { customMetadata: { properties: { account: { const: 'a@b' } } } } },
        ],
      },
    ],
    ['a value that is no object', 'nonsense'],
    ['a rule with no schema of its own', undefined],
  ];
  it.each(otherShapes)('is not read out of %s', (_name, schema) => {
    expect(resolveAccountScope(schema)).toBeNull();
  });
});

describe('what one grant writes', () => {
  it('is the key, the permissions and the schema behind the key', () => {
    const grant = buildAccountGrant('slack-api', 'a@b', ['slack-read-all'], null);

    expect(grant.ruleKey).toBe(accountScopeKey('slack-api', 'a@b'));
    expect(grant.permissions).toEqual(['slack-read-all']);
    expect(grant.schemas).toEqual({ [grant.ruleKey]: buildAccountScopeSchema('slack-api', 'a@b') });
  });

  it('carries the definition of a scope the permission library does not define', () => {
    const base = buildCustomServiceScopeSchema('example.com', 'https');

    const grant = buildAccountGrant('custom_example_com', '', ['any'], base);

    expect(grant.schemas[grant.ruleKey]).toEqual(buildAccountScopeSchema('custom_example_com', ''));
    expect(grant.schemas['custom_example_com']).toEqual(base);
  });

  it.each(['custom_example_com', 'strava'])('is refused for the scope %s without its definition', (scope) => {
    expect(() => buildAccountGrant(scope, '', ['any'], null)).toThrow(AccountScopeError);
    expect(() => buildAccountGrant(scope, '', ['any'], null)).toThrow(scope);
  });

  it('defines only the schema behind the key for a scope the permission library defines', () => {
    const grant = buildAccountGrant('slack-api', '', ['any'], null);

    expect(Object.keys(grant.schemas)).toEqual([grant.ruleKey]);
  });
});

describe('the grants of a policy', () => {
  it('are the generated rules for one account, and no other rule', () => {
    const slack = buildAccountGrant('slack-api', 'a@b', ['slack-read-all'], null);
    const github = buildAccountGrant('github-rest-api', '', ['github-read-all'], null);
    const policy: JsonObject = {
      rules: [
        { 'latchkey-self': ['latchkey-self-read-self-permissions'] },
        { [slack.ruleKey]: slack.permissions },
        { 'linear-api': ['any'] },
        { [github.ruleKey]: github.permissions },
      ],
      schemas: {
        'latchkey-self': { properties: { domain: { const: 'latchkey-self.invalid' } } },
        ...slack.schemas,
        ...github.schemas,
      },
    };

    expect(listAccountGrants(policy)).toEqual([
      { ruleKey: slack.ruleKey, scope: 'slack-api', account: 'a@b', permissions: ['slack-read-all'] },
      { ruleKey: github.ruleKey, scope: 'github-rest-api', account: '', permissions: ['github-read-all'] },
    ]);
  });
});

describe('the schemas a rule resolves to', () => {
  it('are the key and what its schema refers to', () => {
    const grant = buildAccountGrant('slack-api', 'a@b', ['slack-read-all'], null);

    expect(resolvedSchemaNames(grant.ruleKey, grant.schemas)).toEqual(new Set([grant.ruleKey, 'slack-api']));
  });

  it('are the key alone for a key the policy does not define', () => {
    expect(resolvedSchemaNames('slack-api', {})).toEqual(new Set(['slack-api']));
  });

  it('end on a reference that leads back to itself', () => {
    const schemas: JsonObject = { a: { allOf: [{ $ref: '#/$defs/b' }] }, b: { allOf: [{ $ref: '#/$defs/a' }] } };

    expect(resolvedSchemaNames('a', schemas)).toEqual(new Set(['a', 'b']));
  });

  it('name the definition a reference reaches into', () => {
    const schemas: JsonObject = { custom: { properties: { domain: { $ref: '#/$defs/slack-api/properties/domain' } } } };

    expect(resolvedSchemaNames('custom', schemas)).toEqual(new Set(['custom', 'slack-api']));
  });
});
