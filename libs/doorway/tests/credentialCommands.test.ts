import { describe, expect, it } from 'vitest';

import {
  buildCredentialCommandArgv,
  CredentialCommandError,
  describeCredentialCommandFailure,
  fallbackSetCredentialsExample,
  parseCredentialCommandExample,
  setCredentialsExampleFor,
} from '../src/policy/credentialCommands.js';

const AWS_EXAMPLE = 'latchkey auth set-nocurl aws <access-key-id> <secret-access-key>';

function valuesOf(values: Readonly<Record<string, string>>): ReadonlyMap<string, string> {
  return new Map(Object.entries(values));
}

describe('reading an example command', () => {
  it('finds each placeholder among the arguments', () => {
    const parsed = parseCredentialCommandExample(AWS_EXAMPLE);

    expect(parsed.argvTemplate).toEqual(['auth', 'set-nocurl', 'aws', '<access-key-id>', '<secret-access-key>']);
    expect(parsed.parameterNames).toEqual(['access-key-id', 'secret-access-key']);
  });

  it('finds a placeholder inside a quoted argument', () => {
    const parsed = parseCredentialCommandExample('latchkey auth set slack -H "Authorization: Bearer <token>"');

    expect(parsed.argvTemplate).toEqual(['auth', 'set', 'slack', '-H', 'Authorization: Bearer <token>']);
    expect(parsed.parameterNames).toEqual(['token']);
  });

  it('names a repeated placeholder once', () => {
    expect(parseCredentialCommandExample('latchkey auth set-nocurl dup <api_key> <api_key>').parameterNames).toEqual([
      'api_key',
    ]);
  });

  it('takes a path to the program', () => {
    const parsed = parseCredentialCommandExample('/opt/minds/bin/latchkey auth set-nocurl aws <key> <secret>');

    expect(parsed.argvTemplate).toEqual(['auth', 'set-nocurl', 'aws', '<key>', '<secret>']);
  });

  it.each([
    ['latchkey auth set slack --from-keychain', 'no <...> parameters'],
    ['aws configure set aws_access_key_id <key>', 'does not invoke latchkey'],
    ['   ', 'no command'],
    ['latchkey auth set slack -H "Authorization: Bearer <token>', 'could not be parsed'],
  ])('refuses %j', (example, fragment) => {
    expect(() => parseCredentialCommandExample(example)).toThrow(CredentialCommandError);
    expect(() => parseCredentialCommandExample(example)).toThrow(fragment);
  });
});

describe('filling values into a command', () => {
  it('puts each value in its place, trimmed, for the account named', () => {
    const argv = buildCredentialCommandArgv(
      parseCredentialCommandExample(AWS_EXAMPLE),
      valuesOf({ 'access-key-id': 'AKIA-72f1', 'secret-access-key': '  shh-91ba  ' }),
      'alice@example.invalid'
    );

    expect(argv).toEqual(['--account', 'alice@example.invalid', 'auth', 'set-nocurl', 'aws', 'AKIA-72f1', 'shh-91ba']);
  });

  it('fills a placeholder inside a quoted argument', () => {
    const parsed = parseCredentialCommandExample('latchkey auth set slack -H "Authorization: Bearer <token>"');

    expect(buildCredentialCommandArgv(parsed, valuesOf({ token: 'xoxb-4471' }), '')).toEqual([
      '--account',
      '',
      'auth',
      'set',
      'slack',
      '-H',
      'Authorization: Bearer xoxb-4471',
    ]);
  });

  it('fills every occurrence of a placeholder', () => {
    const parsed = parseCredentialCommandExample('latchkey auth set-nocurl dup <api_key> <api_key>');

    expect(buildCredentialCommandArgv(parsed, valuesOf({ api_key: 'k-8823' }), '')).toEqual([
      '--account',
      '',
      'auth',
      'set-nocurl',
      'dup',
      'k-8823',
      'k-8823',
    ]);
  });

  it('keeps a value that looks like a placeholder as it is', () => {
    const argv = buildCredentialCommandArgv(
      parseCredentialCommandExample(AWS_EXAMPLE),
      valuesOf({ 'access-key-id': '<secret-access-key>', 'secret-access-key': 'shh-91ba' }),
      ''
    );

    expect(argv.slice(-2)).toEqual(['<secret-access-key>', 'shh-91ba']);
  });

  it.each(['', '   '])('refuses the blank value %j, naming what is missing', (blankValue) => {
    const fill = (): readonly string[] =>
      buildCredentialCommandArgv(
        parseCredentialCommandExample(AWS_EXAMPLE),
        valuesOf({ 'access-key-id': 'AKIA-72f1', 'secret-access-key': blankValue }),
        ''
      );

    expect(fill).toThrow(CredentialCommandError);
    expect(fill).toThrow('secret-access-key');
  });

  it('refuses a value that was not given', () => {
    expect(() =>
      buildCredentialCommandArgv(
        parseCredentialCommandExample(AWS_EXAMPLE),
        valuesOf({ 'access-key-id': 'AKIA-72f1' }),
        ''
      )
    ).toThrow('no value was supplied');
  });
});

describe('what a refused command said', () => {
  it('keeps the explanation and drops the example', () => {
    const detail =
      "Error: The provided access key ID doesn't look like an AWS access key ID " +
      '(expected to start with AKIA or ASIA).\nExample: <access-key-id>';

    expect(describeCredentialCommandFailure(detail)).toBe(
      "The provided access key ID doesn't look like an AWS access key ID (expected to start with AKIA or ASIA)."
    );
  });

  it('drops an example that is a command for a terminal', () => {
    const described = describeCredentialCommandFailure(
      'Error: Expected exactly two arguments: <access-key-id> <secret-access-key>.\n' +
        'Example: latchkey auth set-nocurl aws <access-key-id> <secret-access-key>'
    );

    expect(described).toBe('Expected exactly two arguments: <access-key-id> <secret-access-key>.');
  });

  it('drops the frames of a crash', () => {
    const detail =
      'file:///opt/latchkey/dist/src/apiCredentials/store.js:73\n' +
      'ApiCredentialStoreError: Failed to write credential store: Invalid key length\n' +
      '    at ApiCredentialStore.saveStoreData (file:///opt/latchkey/store.js:73:19)\n' +
      '    at ApiCredentialStore.save (file:///opt/latchkey/store.js:123:14)';

    expect(describeCredentialCommandFailure(detail)).toBe(
      'ApiCredentialStoreError: Failed to write credential store: Invalid key length'
    );
  });

  it('cuts a crash short', () => {
    const described = describeCredentialCommandFailure('boom '.repeat(200));

    expect(described.endsWith('...')).toBe(true);
    expect(described.length).toBeLessThanOrEqual(303);
  });

  it('is empty when only usage lines are left', () => {
    expect(describeCredentialCommandFailure('Usage: latchkey auth set <service>\n\n')).toBe('');
  });
});

describe('the command of a service that suggests none', () => {
  it('asks for one token, sent under the header the service takes', () => {
    expect(fallbackSetCredentialsExample('custom_https_api_example_com', null)).toBe(
      "latchkey auth set custom_https_api_example_com -H 'Authorization: Bearer <token>'"
    );
    const keyed = fallbackSetCredentialsExample('custom_https_api_example_com', 'X-Api-Key: {token}');
    expect(keyed).toBe("latchkey auth set custom_https_api_example_com -H 'X-Api-Key: <token>'");

    const parsed = parseCredentialCommandExample(keyed);

    expect(parsed.parameterNames).toEqual(['token']);
    expect(buildCredentialCommandArgv(parsed, valuesOf({ token: 'k-1' }), '')).toEqual([
      '--account',
      '',
      'auth',
      'set',
      'custom_https_api_example_com',
      '-H',
      'X-Api-Key: k-1',
    ]);
  });

  it.each(['Cookie: session="{token}"; theme=dark', 'X-Sig: {token}\\v1', "X-Note: it's {token}"])(
    'brings the header %j back whole from the command it was quoted into',
    (header) => {
      const parsed = parseCredentialCommandExample(fallbackSetCredentialsExample('custom_x', header));

      expect(buildCredentialCommandArgv(parsed, valuesOf({ token: 'k-1' }), '').at(-1)).toBe(
        header.replace('{token}', 'k-1')
      );
    }
  );
});

describe('the command a credentials form is built from', () => {
  const reported = 'latchkey auth set custom_x -H "Authorization: Bearer <token>"';

  it('is the one for a registration’s own header, over what latchkey reports', () => {
    expect(setCredentialsExampleFor('custom_x', reported, 'X-Api-Key: {token}')).toBe(
      "latchkey auth set custom_x -H 'X-Api-Key: <token>'"
    );
  });

  it('is what latchkey reports for a service with no header of its own, or with the default one', () => {
    expect(setCredentialsExampleFor('aws', AWS_EXAMPLE, null)).toBe(AWS_EXAMPLE);
    expect(setCredentialsExampleFor('custom_x', reported, 'Authorization: Bearer {token}')).toBe(reported);
  });

  it('is the bearer default for a service that reports nothing', () => {
    expect(setCredentialsExampleFor('custom_x', null, null)).toBe(
      "latchkey auth set custom_x -H 'Authorization: Bearer <token>'"
    );
  });
});
