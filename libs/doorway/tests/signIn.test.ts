import { readFileSync } from 'node:fs';
import { join } from 'node:path';

import { describe, expect, it } from 'vitest';

import { describeSignIn } from '../src/operations/catalog.js';
import type { CatalogSignIn } from '../src/operations/types.js';
import { VECTORS_DIRECTORY } from './support.js';

/**
 * The cases of `tests/vectors/sign_in.json`: what latchkey says of a service,
 * and how an account of it is then connected. The handlers the desktop's
 * backend answers a catalog and `credentials/add` with are run against the
 * same cases, so the two offer typed credentials for the same services.
 */

interface SignInCase {
  readonly name: string;
  readonly service: string;
  readonly credential_header: string | null;
  readonly description: {
    readonly auth_options: readonly string[];
    readonly is_system_browser_login_supported: boolean;
    readonly set_credentials_example: string | null;
  } | null;
  readonly sign_in: CatalogSignIn;
  /** The arguments of the command typed credentials are stored with, or null for a service that takes none. */
  readonly command: readonly string[] | null;
}

const CASES = (JSON.parse(readFileSync(join(VECTORS_DIRECTORY, 'sign_in.json'), 'utf-8')) as { cases: SignInCase[] })
  .cases;

describe('how an account of a service is connected', () => {
  it('names each case once', () => {
    const names = CASES.map((signInCase) => signInCase.name);

    expect(CASES.length).toBeGreaterThan(0);
    expect(new Set(names).size).toBe(names.length);
  });

  it.each(CASES)('$name', (signInCase) => {
    const described = signInCase.description;

    const { signIn, credentialCommand } = describeSignIn(
      signInCase.service,
      described === null
        ? null
        : {
            authOptions: described.auth_options,
            isSystemBrowserLoginSupported: described.is_system_browser_login_supported,
            setCredentialsExample: described.set_credentials_example,
            accounts: [],
          },
      signInCase.credential_header
    );

    expect(signIn).toEqual(signInCase.sign_in);
    expect(credentialCommand?.argvTemplate ?? null).toEqual(signInCase.command);
  });
});
