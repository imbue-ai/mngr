import { readFileSync } from 'node:fs';
import { join } from 'node:path';

import { describe, expect, it } from 'vitest';

import {
  NonceCache,
  requestSignatureOf,
  signAnswer,
  signStreamTrailer,
  verifyContentDigest,
  verifyRequest,
  verifyRequestHead,
  type AudienceResolution,
  type RequestVerdict,
  type SignedRequest,
} from '../src/signed/profile.js';
import {
  fingerprintOf,
  generatePrivateKeyText,
  parsePrivateKey,
  parsePublicKeyLine,
  publicKeyLineOf,
  readAuthorizedKeys,
  SshKeyError,
} from '../src/signed/sshKeys.js';
import {
  describeAnswerFault,
  describeStreamTrailerFault,
  keyIdOf,
  makeSigner,
  publicKeyOfLine,
  readSshFixture,
  signRequest,
  type RequestToSign,
  type SignedRequestHeaders,
  type TestSigner,
} from './signedClient.js';
import { VECTORS_DIRECTORY } from './support.js';

interface RequestCase {
  readonly name: string;
  readonly expect_valid: boolean;
  readonly method: string;
  readonly url: string;
  readonly audience: string;
  readonly authorized_key_line: string;
  readonly body_b64: string;
  readonly verify_at: number;
  readonly headers: Readonly<Record<string, string>>;
}

interface ResponseCase {
  readonly name: string;
  readonly expect_valid: boolean;
  readonly status_code: number;
  readonly host_key_line: string;
  readonly host_key_id: string;
  readonly request_headers: { readonly Signature: string };
  readonly request_method: string;
  readonly request_url: string;
  readonly body_b64: string;
  readonly verify_at: number;
  readonly headers: Readonly<Record<string, string>>;
}

interface StreamCase {
  readonly name: string;
  readonly expect_valid: boolean;
  readonly host_key_line: string;
  readonly host_key_id: string;
  readonly stream_bytes_b64: string;
  readonly request_signature: string;
  readonly created: number;
  readonly verify_at: number;
  readonly signature: string;
}

const PROFILE_CASES = JSON.parse(
  readFileSync(join(VECTORS_DIRECTORY, 'signing', 'owner_exec_vectors.json'), 'utf-8')
) as {
  readonly requests: readonly RequestCase[];
  readonly responses: readonly ResponseCase[];
  readonly streams: readonly StreamCase[];
};

function lowerCased(headers: Readonly<Record<string, string>>): Record<string, string> {
  return Object.fromEntries(Object.entries(headers).map(([name, value]) => [name.toLowerCase(), value]));
}

function signedRequestOf(
  method: string,
  path: string,
  body: Buffer,
  headers: Readonly<Record<string, string | undefined>>
): SignedRequest {
  return {
    method,
    path,
    contentDigest: headers['Content-Digest'],
    audience: headers['X-Exec-Audience'],
    publicKeyLine: headers['X-Exec-Public-Key'],
    signatureInput: headers['Signature-Input'],
    signature: headers['Signature'],
    body,
  };
}

/** A doorway whose audience is the one given, and for which the keys of these lines may sign. */
function doorwayFor(audience: string, authorizedKeyLines: readonly string[]) {
  return (named: string): AudienceResolution =>
    named === audience
      ? { kind: 'ACCEPTED', authorizedKeys: readAuthorizedKeys(authorizedKeyLines.join('\n')), hostId: undefined }
      : { kind: 'WRONG_AUDIENCE' };
}

/** What the verifier makes of a request case of the profile, at the time the case is verified at. */
function verdictOfCase(requestCase: RequestCase): RequestVerdict {
  return verifyRequest(
    signedRequestOf(
      requestCase.method,
      new URL(requestCase.url).pathname,
      Buffer.from(requestCase.body_b64, 'base64'),
      requestCase.headers
    ),
    doorwayFor(requestCase.audience, [requestCase.authorized_key_line]),
    requestCase.verify_at,
    new NonceCache()
  );
}

describe('the verifier answers each request case of the profile', () => {
  it.each(PROFILE_CASES.requests)('$name', (requestCase) => {
    expect(verdictOfCase(requestCase).isAccepted).toBe(requestCase.expect_valid);
  });

  it.each(PROFILE_CASES.requests)('$name, by its headers first and its body after', (requestCase) => {
    const body = Buffer.from(requestCase.body_b64, 'base64');
    const request = signedRequestOf(requestCase.method, new URL(requestCase.url).pathname, body, requestCase.headers);

    const head = verifyRequestHead(
      request,
      doorwayFor(requestCase.audience, [requestCase.authorized_key_line]),
      requestCase.verify_at,
      new NonceCache()
    );
    const isDigestTheBodys = verifyContentDigest(request.contentDigest, body) === null;

    expect(head.isAccepted && isDigestTheBodys).toBe(requestCase.expect_valid);
  });

  it('refuses each case that is not valid for what is wrong with it', () => {
    const refusalByName = Object.fromEntries(
      PROFILE_CASES.requests
        .filter((requestCase) => !requestCase.expect_valid)
        .map((requestCase) => [requestCase.name, verdictOfCase(requestCase)])
    );

    expect(refusalByName).toEqual({
      'run-unauthorized-key': refused('UNKNOWN_KEY'),
      'run-wrong-audience': refused('WRONG_AUDIENCE'),
      'run-tampered-body': refused('BAD_DIGEST'),
      'run-expired': { isAccepted: false, refusal: { code: 'CLOCK_REFUSED' } },
    });
  });
});

function refused(detail: string): RequestVerdict {
  return { isAccepted: false, refusal: { code: 'SIGNATURE_REFUSED', detail } } as RequestVerdict;
}

describe('the answer cases of the profile', () => {
  it.each(PROFILE_CASES.responses)('are told apart by the rules a client holds an answer to: $name', (responseCase) => {
    const fault = describeAnswerFault(
      {
        status: responseCase.status_code,
        body: Buffer.from(responseCase.body_b64, 'base64'),
        headers: lowerCased(responseCase.headers),
      },
      {
        method: responseCase.request_method,
        path: new URL(responseCase.request_url).pathname,
        signatureHeader: responseCase.request_headers.Signature,
      },
      publicKeyOfLine(responseCase.host_key_line),
      responseCase.verify_at
    );

    expect(keyIdOf(publicKeyOfLine(responseCase.host_key_line))).toBe(responseCase.host_key_id);
    expect(fault === null).toBe(responseCase.expect_valid);
  });

  it.each(PROFILE_CASES.responses.filter((responseCase) => responseCase.expect_valid))(
    'are answered by the signer with an answer those rules accept, and none they accept once it is altered: $name',
    (responseCase) => {
      const answerKey = parsePrivateKey(generatePrivateKeyText());
      const body = Buffer.from(responseCase.body_b64, 'base64');
      const request = {
        method: responseCase.request_method,
        path: new URL(responseCase.request_url).pathname,
        signatureHeader: responseCase.request_headers.Signature,
      };
      const requestSignature = requestSignatureOf(request.signatureHeader);
      expect(requestSignature).not.toBeNull();

      const headers = lowerCased({
        ...signAnswer(
          answerKey,
          responseCase.status_code,
          body,
          { method: request.method, path: request.path, signature: requestSignature! },
          responseCase.verify_at
        ),
      });
      const faultOf = (
        changed: {
          status?: number;
          body?: Buffer;
          method?: string;
          path?: string;
          signatureHeader?: string;
          key?: Buffer;
          now?: number;
          headers?: Record<string, string>;
        } = {}
      ) =>
        describeAnswerFault(
          {
            status: changed.status ?? responseCase.status_code,
            body: changed.body ?? body,
            headers: { ...headers, ...changed.headers },
          },
          {
            method: changed.method ?? request.method,
            path: changed.path ?? request.path,
            signatureHeader: changed.signatureHeader ?? request.signatureHeader,
          },
          changed.key ?? answerKey.publicKey,
          changed.now ?? responseCase.verify_at
        );

      expect(faultOf()).toBeNull();
      expect(faultOf({ status: 409 })).not.toBeNull();
      expect(faultOf({ body: Buffer.from('{"written":false}') })).not.toBeNull();
      expect(faultOf({ method: 'GET' })).not.toBeNull();
      expect(faultOf({ path: '/another' })).not.toBeNull();
      expect(faultOf({ signatureHeader: `sig1=:${Buffer.alloc(64, 7).toString('base64')}:` })).not.toBeNull();
      expect(faultOf({ key: publicKeyOfLine(responseCase.host_key_line) })).not.toBeNull();
      expect(faultOf({ now: responseCase.verify_at + 301 })).not.toBeNull();
      expect(
        faultOf({ headers: { 'signature-input': headers['signature-input']!.replace('-resp"', '"') } })
      ).not.toBeNull();
    }
  );
});

describe('the stream cases of the profile', () => {
  it.each(PROFILE_CASES.streams)('are told apart by the rules a client holds a stream to: $name', (streamCase) => {
    const fault = describeStreamTrailerFault(
      Buffer.from(streamCase.stream_bytes_b64, 'base64'),
      streamCase.request_signature,
      {
        created: streamCase.created,
        keyid: streamCase.host_key_id,
        tag: 'imbue-owner-exec-stream',
        signature: streamCase.signature,
      },
      publicKeyOfLine(streamCase.host_key_line),
      streamCase.verify_at
    );

    expect(fault === null).toBe(streamCase.expect_valid);
  });

  it.each(PROFILE_CASES.streams.filter((streamCase) => streamCase.expect_valid))(
    'are closed by the signer with a line those rules accept, and none they accept once it is altered: $name',
    (streamCase) => {
      const answerKey = parsePrivateKey(generatePrivateKeyText());
      const streamBytes = Buffer.from(streamCase.stream_bytes_b64, 'base64');

      const trailer = signStreamTrailer(answerKey, streamBytes, streamCase.request_signature, streamCase.created);
      const faultOf = (
        changed: { bytes?: Buffer; requestSignature?: string; created?: number; key?: Buffer; now?: number } = {}
      ) =>
        describeStreamTrailerFault(
          changed.bytes ?? streamBytes,
          changed.requestSignature ?? streamCase.request_signature,
          { ...trailer, created: changed.created ?? trailer.created },
          changed.key ?? answerKey.publicKey,
          changed.now ?? streamCase.verify_at
        );

      expect(trailer).toMatchObject({ type: 'signature', keyid: answerKey.keyId, tag: 'imbue-owner-exec-stream' });
      expect(faultOf()).toBeNull();
      expect(faultOf({ bytes: Buffer.concat([streamBytes, Buffer.from('\n')]) })).not.toBeNull();
      expect(faultOf({ requestSignature: Buffer.alloc(64, 7).toString('base64') })).not.toBeNull();
      expect(faultOf({ created: trailer.created + 1 })).not.toBeNull();
      expect(faultOf({ key: publicKeyOfLine(streamCase.host_key_line) })).not.toBeNull();
      expect(faultOf({ now: streamCase.verify_at + 301 })).not.toBeNull();
    }
  );
});

describe('the verifier of a request', () => {
  const AUDIENCE = 'vm:host-6a01';
  const NOW = 1_800_000_000;
  const PATH = '/doorway/v1/signed';
  const BODY = Buffer.from('{"a":"body"}');

  interface Attempt {
    readonly signer?: TestSigner;
    readonly sign?: Partial<RequestToSign>;
    /** Headers to send in place of the signed ones, with undefined for one to leave out. */
    readonly headers?: Partial<Record<keyof SignedRequestHeaders, string | undefined>>;
    readonly method?: string;
    readonly path?: string;
    readonly body?: Buffer;
    readonly authorizedKeyLines?: readonly string[];
    readonly now?: number;
    readonly nonces?: NonceCache;
    readonly rewriteInput?: (signatureInput: string) => string;
  }

  const owner = makeSigner();

  function attempt(options: Attempt = {}): RequestVerdict {
    const signer = options.signer ?? owner;
    const signed = signRequest(signer, {
      method: 'POST',
      path: PATH,
      body: BODY,
      audience: AUDIENCE,
      created: NOW,
      ...options.sign,
    });
    const headers: Record<string, string | undefined> = { ...signed, ...options.headers };
    if (options.rewriteInput !== undefined) {
      headers['Signature-Input'] = options.rewriteInput(signed['Signature-Input']);
    }
    return verifyRequest(
      signedRequestOf(options.method ?? 'POST', options.path ?? PATH, options.body ?? BODY, headers),
      doorwayFor(AUDIENCE, options.authorizedKeyLines ?? [owner.publicKeyLine]),
      options.now ?? NOW,
      options.nonces ?? new NonceCache()
    );
  }

  it('accepts a request its owner signed, and names the key that signed', () => {
    expect(attempt()).toEqual({ isAccepted: true, keyId: owner.keyId, hostId: undefined });
  });

  it('accepts a request that names its algorithm, when that is the profile’s', () => {
    expect(attempt({ sign: { algorithm: 'ed25519' } }).isAccepted).toBe(true);
    expect(attempt({ sign: { algorithm: 'rsa-pss-sha512' } })).toEqual(refused('MALFORMED'));
  });

  it.each<[string, Attempt, RequestVerdict]>([
    ['for another audience', { sign: { audience: 'vm:host-other' } }, refused('WRONG_AUDIENCE')],
    ['for the audience of a container', { sign: { audience: 'container:host-6a01' } }, refused('WRONG_AUDIENCE')],
    ['with no audience', { headers: { 'X-Exec-Audience': undefined } }, refused('WRONG_AUDIENCE')],
    ['signed by a key that is not authorized', { signer: makeSigner() }, refused('UNKNOWN_KEY')],
    ['with no key', { headers: { 'X-Exec-Public-Key': undefined } }, refused('MALFORMED')],
    [
      'that presents an RSA key',
      { headers: { 'X-Exec-Public-Key': readSshFixture('host_rsa_key.pub').trim() } },
      refused('UNKNOWN_KEY'),
    ],
    [
      'that presents an authorized key it was not signed with',
      { signer: makeSigner(), headers: { 'X-Exec-Public-Key': owner.publicKeyLine } },
      refused('MALFORMED'),
    ],
    ['with no signature input', { headers: { 'Signature-Input': undefined } }, refused('MALFORMED')],
    ['with no signature', { headers: { Signature: undefined } }, refused('MALFORMED')],
    [
      'whose signature is labelled otherwise',
      { rewriteInput: (input) => input.replace('sig1=', 'sig2=') },
      refused('MALFORMED'),
    ],
    [
      'that covers fewer components',
      { rewriteInput: (input) => input.replace(' "x-exec-audience"', '') },
      refused('MALFORMED'),
    ],
    [
      'that covers them in another order',
      { rewriteInput: (input) => input.replace('"@method" "@path"', '"@path" "@method"') },
      refused('MALFORMED'),
    ],
    [
      'with another tag',
      { rewriteInput: (input) => input.replace('imbue-owner-exec', 'imbue-owner-exec-resp') },
      refused('MALFORMED'),
    ],
    ['with a parameter too many', { rewriteInput: (input) => `${input};extra="1"` }, refused('MALFORMED')],
    ['with a parameter twice', { rewriteInput: (input) => `${input};created=${String(NOW)}` }, refused('MALFORMED')],
    [
      'with its parameters in another order',
      { rewriteInput: (input) => input.replace(/;created=([0-9]+);expires=([0-9]+)/, ';expires=$2;created=$1') },
      refused('MALFORMED'),
    ],
    [
      'with a space in its parameters',
      { rewriteInput: (input) => input.replace(';expires', '; expires') },
      refused('MALFORMED'),
    ],
    ['with text after its parameters', { rewriteInput: (input) => `${input}, sig2=()` }, refused('MALFORMED')],
    ['with a nonce of fifteen characters', { sign: { nonce: 'a'.repeat(15) } }, refused('MALFORMED')],
    ['that expires as it is created', { sign: { expires: NOW } }, refused('MALFORMED')],
    ['that expires more than five minutes on', { sign: { expires: NOW + 301 } }, refused('MALFORMED')],
    [
      'created more than a minute ago',
      { sign: { created: NOW - 61, expires: NOW + 30 } },
      { isAccepted: false, refusal: { code: 'CLOCK_REFUSED' } },
    ],
    [
      'created more than a minute ahead',
      { sign: { created: NOW + 61 } },
      { isAccepted: false, refusal: { code: 'CLOCK_REFUSED' } },
    ],
    ['that has expired', { sign: { created: NOW - 60 } }, { isAccepted: false, refusal: { code: 'CLOCK_REFUSED' } }],
    ['whose body is another', { body: Buffer.from('{"another":"body"}') }, refused('BAD_DIGEST')],
    ['with no digest', { headers: { 'Content-Digest': undefined } }, refused('BAD_DIGEST')],
    ['sent with another method', { method: 'GET' }, refused('BAD_SIGNATURE')],
    ['sent to another path', { path: '/doorway/v1/signed/key' }, refused('BAD_SIGNATURE')],
    [
      'whose signature is another request’s',
      { headers: { Signature: `sig1=:${Buffer.alloc(64, 9).toString('base64')}:` } },
      refused('BAD_SIGNATURE'),
    ],
    [
      'whose signature is not 64 bytes',
      { headers: { Signature: `sig1=:${Buffer.alloc(63, 9).toString('base64')}:` } },
      refused('MALFORMED'),
    ],
  ])('refuses a request %s', (_name, options, verdict) => {
    expect(attempt(options)).toEqual(verdict);
  });

  it('accepts a request at each edge of its minute', () => {
    expect(attempt({ sign: { created: NOW - 59 } }).isAccepted).toBe(true);
    expect(attempt({ sign: { created: NOW + 60 } }).isAccepted).toBe(true);
    expect(attempt({ sign: { created: NOW - 60, expires: NOW + 240 } }).isAccepted).toBe(true);
  });

  it('refuses the same request a second time, and a second request with the first one’s nonce', () => {
    const nonces = new NonceCache();
    const nonce = 'a-nonce-of-enough-characters';

    const first = attempt({ nonces, sign: { nonce } });
    const again = attempt({ nonces, sign: { nonce } });
    const another = attempt({ nonces, sign: { nonce, created: NOW + 1 }, now: NOW + 1 });

    expect(first.isAccepted).toBe(true);
    expect(again).toEqual(refused('REPLAYED'));
    expect(another).toEqual(refused('REPLAYED'));
  });

  it('uses up no nonce for a request it refuses at an earlier step', () => {
    const nonces = new NonceCache();
    const nonce = 'a-nonce-of-enough-characters';

    const refusedOnes = [
      attempt({ nonces, sign: { nonce, audience: 'vm:host-other' } }),
      attempt({ nonces, sign: { nonce }, signer: makeSigner() }),
      attempt({ nonces, sign: { nonce, created: NOW - 600 } }),
      attempt({ nonces, sign: { nonce }, body: Buffer.from('another') }),
      attempt({ nonces, sign: { nonce }, method: 'GET' }),
    ];
    const accepted = attempt({ nonces, sign: { nonce } });

    expect(refusedOnes.map((verdict) => verdict.isAccepted)).toEqual([false, false, false, false, false]);
    expect(accepted.isAccepted).toBe(true);
  });

  it('remembers a nonce for as long as its request would be accepted again, and no longer', () => {
    const nonces = new NonceCache();
    const nonce = 'a-nonce-of-enough-characters';
    // Signed a minute ahead of the doorway's clock, so accepted for two minutes of that clock.
    const early = { nonce, created: NOW + 60 };

    expect(attempt({ nonces, sign: early }).isAccepted).toBe(true);
    expect(attempt({ nonces, sign: early, now: NOW + 119 })).toEqual(refused('REPLAYED'));
    expect(attempt({ nonces, sign: { nonce, created: NOW + 120 }, now: NOW + 120 }).isAccepted).toBe(true);
  });

  it('refuses a request whose nonce it has no room to remember', () => {
    const nonces = new NonceCache(2);

    const verdicts = ['first', 'second', 'third'].map((name) =>
      attempt({ nonces, sign: { nonce: `${name}-nonce-of-enough-characters` } })
    );
    const later = attempt({
      nonces,
      sign: { nonce: 'a-later-nonce-of-enough-characters', created: NOW + 61 },
      now: NOW + 61,
    });

    expect(verdicts.map((verdict) => verdict.isAccepted)).toEqual([true, true, false]);
    expect(verdicts[2]).toEqual(refused('REPLAYED'));
    expect(later.isAccepted).toBe(true);
  });

  it('hands on the host a doorway that serves several resolved the audience to, and its word that web access is closed', () => {
    const signed = signRequest(owner, { method: 'POST', path: PATH, body: BODY, audience: AUDIENCE, created: NOW });
    const request = signedRequestOf('POST', PATH, BODY, { ...signed });

    const accepted = verifyRequest(
      request,
      () => ({ kind: 'ACCEPTED', authorizedKeys: [owner.publicKey], hostId: 'host-6a01' }),
      NOW,
      new NonceCache()
    );
    const closed = verifyRequest(request, () => ({ kind: 'WEB_ACCESS_CLOSED' }), NOW, new NonceCache());

    expect(accepted).toEqual({ isAccepted: true, keyId: owner.keyId, hostId: 'host-6a01' });
    expect(closed).toEqual({ isAccepted: false, refusal: { code: 'WEB_ACCESS_CLOSED' } });
  });
});

describe('the verifier of a request whose body it has not read', () => {
  const AUDIENCE = 'vm:host-6a01';
  const NOW = 1_800_000_000;
  const PATH = '/doorway/v1/signed';
  const BODY = Buffer.from('{"a":"body"}');
  const owner = makeSigner();

  interface HeadAttempt {
    readonly signer?: TestSigner;
    readonly sign?: Partial<RequestToSign>;
    /** Headers to send in place of the signed ones, with undefined for one to leave out. */
    readonly headers?: Partial<Record<keyof SignedRequestHeaders, string | undefined>>;
    readonly method?: string;
    readonly now?: number;
    readonly nonces?: NonceCache;
  }

  function attemptHead(options: HeadAttempt = {}): RequestVerdict {
    const signed = signRequest(options.signer ?? owner, {
      method: 'POST',
      path: PATH,
      body: BODY,
      audience: AUDIENCE,
      created: NOW,
      ...options.sign,
    });
    return verifyRequestHead(
      signedRequestOf(options.method ?? 'POST', PATH, BODY, { ...signed, ...options.headers }),
      doorwayFor(AUDIENCE, [owner.publicKeyLine]),
      options.now ?? NOW,
      options.nonces ?? new NonceCache()
    );
  }

  it('accepts a request its owner signed, whatever body then arrives, and leaves the digest to be held to that body', () => {
    const signed = signRequest(owner, { method: 'POST', path: PATH, body: BODY, audience: AUDIENCE, created: NOW });

    expect(attemptHead()).toEqual({ isAccepted: true, keyId: owner.keyId, hostId: undefined });
    expect(verifyContentDigest(signed['Content-Digest'], BODY)).toBeNull();
    expect(verifyContentDigest(signed['Content-Digest'], Buffer.from('another body'))).toEqual({
      code: 'SIGNATURE_REFUSED',
      detail: 'BAD_DIGEST',
    });
    expect(verifyContentDigest(undefined, BODY)).toEqual({ code: 'SIGNATURE_REFUSED', detail: 'BAD_DIGEST' });
  });

  it.each<[string, HeadAttempt, RequestVerdict]>([
    ['for another audience', { sign: { audience: 'vm:host-other' } }, refused('WRONG_AUDIENCE')],
    ['signed by a key that may not sign', { signer: makeSigner() }, refused('UNKNOWN_KEY')],
    ['with no signature', { headers: { Signature: undefined } }, refused('MALFORMED')],
    ['signed too long ago', { sign: { created: NOW - 61 } }, { isAccepted: false, refusal: { code: 'CLOCK_REFUSED' } }],
    ['that names no digest', { headers: { 'Content-Digest': undefined } }, refused('BAD_DIGEST')],
    [
      'that names another digest than it was signed with',
      { headers: { 'Content-Digest': 'sha-256=:47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU=:' } },
      refused('BAD_SIGNATURE'),
    ],
    ['sent with another method than it was signed for', { method: 'GET' }, refused('BAD_SIGNATURE')],
  ])('refuses one %s', (_name, options, verdict) => {
    expect(attemptHead(options)).toEqual(verdict);
  });

  it('holds a request to its signature before its digest, where one that is read whole is held to its digest first', () => {
    const signedForAnotherBody = signRequest(owner, {
      method: 'GET',
      path: PATH,
      body: Buffer.from('another body'),
      audience: AUDIENCE,
      created: NOW,
    });
    const request = signedRequestOf('POST', PATH, BODY, { ...signedForAnotherBody });
    const resolve = doorwayFor(AUDIENCE, [owner.publicKeyLine]);

    expect(verifyRequest(request, resolve, NOW, new NonceCache())).toEqual(refused('BAD_DIGEST'));
    expect(verifyRequestHead(request, resolve, NOW, new NonceCache())).toEqual(refused('BAD_SIGNATURE'));
  });

  it('claims the nonce, so the same headers are refused a second time, by either way of verifying', () => {
    const nonces = new NonceCache();
    const nonce = 'a-nonce-of-enough-characters';

    const first = attemptHead({ nonces, sign: { nonce } });
    const again = attemptHead({ nonces, sign: { nonce } });
    const signed = signRequest(owner, { method: 'POST', path: PATH, body: BODY, audience: AUDIENCE, created: NOW, nonce });
    const whole = verifyRequest(
      signedRequestOf('POST', PATH, BODY, { ...signed }),
      doorwayFor(AUDIENCE, [owner.publicKeyLine]),
      NOW,
      nonces
    );

    expect(first.isAccepted).toBe(true);
    expect(again).toEqual(refused('REPLAYED'));
    expect(whole).toEqual(refused('REPLAYED'));
  });

  it('uses up no nonce for a request it refuses', () => {
    const nonces = new NonceCache();
    const nonce = 'a-nonce-of-enough-characters';

    const refusedOnes = [
      attemptHead({ nonces, sign: { nonce, audience: 'vm:host-other' } }),
      attemptHead({ nonces, sign: { nonce }, signer: makeSigner() }),
      attemptHead({ nonces, sign: { nonce, created: NOW - 600 } }),
      attemptHead({ nonces, sign: { nonce }, headers: { 'Content-Digest': undefined } }),
      attemptHead({ nonces, sign: { nonce }, method: 'GET' }),
    ];
    const accepted = attemptHead({ nonces, sign: { nonce } });

    expect(refusedOnes.map((verdict) => verdict.isAccepted)).toEqual([false, false, false, false, false]);
    expect(accepted.isAccepted).toBe(true);
  });
});

describe('the keys that may sign', () => {
  const owner = makeSigner();
  const other = makeSigner();

  it('are the plain ssh-ed25519 lines of an authorized_keys file, with or without a comment', () => {
    const keys = readAuthorizedKeys(
      [
        '# the keys of this machine',
        '',
        owner.publicKeyLine,
        `   ${other.publicKeyLine} someone@a-laptop with a comment of several words  `,
        `${readSshFixture('host_ed25519_key.pub').trim()}\r`,
      ].join('\n')
    );

    expect(keys.map((key) => key.toString('hex'))).toEqual([
      owner.publicKey.toString('hex'),
      other.publicKey.toString('hex'),
      publicKeyOfLine(readSshFixture('host_ed25519_key.pub')).toString('hex'),
    ]);
  });

  it.each([
    ['an option before the key type', `restrict ${owner.publicKeyLine}`],
    ['a command', `command="/usr/bin/true" ${owner.publicKeyLine}`],
    ['an origin', `from="10.0.0.0/8" ${owner.publicKeyLine}`],
    ['several options', `no-pty,no-agent-forwarding ${owner.publicKeyLine}`],
    ['a certificate authority', `cert-authority ${owner.publicKeyLine}`],
    [
      'an option that quotes a key line',
      `command="${owner.publicKeyLine}" ${readSshFixture('host_rsa_key.pub').trim()}`,
    ],
    ['an RSA key', readSshFixture('host_rsa_key.pub').trim()],
    ['an ECDSA key', readSshFixture('host_ecdsa_key.pub').trim()],
    ['a certificate', owner.publicKeyLine.replace('ssh-ed25519 ', 'ssh-ed25519-cert-v01@openssh.com ')],
    ['a security key', owner.publicKeyLine.replace('ssh-ed25519 ', 'sk-ssh-ed25519@openssh.com ')],
    ['a key type with no key', 'ssh-ed25519'],
    ['a key that is cut short', owner.publicKeyLine.slice(0, -8)],
    [
      'a key with bytes after it',
      `ssh-ed25519 ${Buffer.concat([Buffer.from(owner.publicKeyLine.split(' ')[1]!, 'base64'), Buffer.alloc(4)]).toString('base64')}`,
    ],
    [
      'an RSA key under the Ed25519 type',
      readSshFixture('host_rsa_key.pub').trim().replace('ssh-rsa ', 'ssh-ed25519 '),
    ],
    ['a key whose text is not base64', `ssh-ed25519 ${owner.publicKeyLine.split(' ')[1]!.replace('A', '*')}`],
    ['a comment line that names a key', `# ${owner.publicKeyLine}`],
    ['a byte order mark before the key type', `\uFEFF${owner.publicKeyLine}`],
    ['a no-break space before the key type', `\u00A0${owner.publicKeyLine}`],
  ])('leave out a line with %s', (_name, line) => {
    expect(readAuthorizedKeys(`${line}\n`)).toEqual([]);
    expect(readAuthorizedKeys(`${line}\n${other.publicKeyLine}\n`)).toHaveLength(1);
  });

  it('are read from a line with a long run of spaces inside it in the time its length takes', () => {
    // A key a request presents is a header its sender chose. Trimmed by a pattern that tries every space of the
    // run again, this line holds the doorway for tens of seconds.
    const line = `${owner.publicKeyLine}${' '.repeat(100_000)}a comment`;

    const startedAt = performance.now();
    const publicKey = parsePublicKeyLine(line);
    const elapsedMilliseconds = performance.now() - startedAt;

    expect(publicKey?.equals(owner.publicKey)).toBe(true);
    expect(elapsedMilliseconds).toBeLessThan(1_000);
  });

  it('are named by the fingerprint ssh-keygen prints, and written as the line it writes', () => {
    const line = readSshFixture('host_ed25519_key.pub');
    const publicKey = parsePublicKeyLine(line);

    expect(publicKey).not.toBeNull();
    expect(fingerprintOf(publicKey!)).toBe('SHA256:Yqy09gqN2d92xPgSiLtNgp1kS3j2d+x6eeNtavCrfc0');
    expect(publicKeyLineOf(publicKey!)).toBe(line.split(' ').slice(0, 2).join(' '));
    expect(fingerprintOf(owner.publicKey)).toBe(owner.keyId);
    expect(publicKeyLineOf(owner.publicKey)).toBe(owner.publicKeyLine);
  });
});

describe('the key answers are signed with', () => {
  it('is read from a file ssh-keygen wrote', () => {
    const answerKey = parsePrivateKey(readSshFixture('host_ed25519_key'));

    expect(publicKeyLineOf(answerKey.publicKey)).toBe(
      readSshFixture('host_ed25519_key.pub').split(' ').slice(0, 2).join(' ')
    );
    expect(answerKey.keyId).toBe('SHA256:Yqy09gqN2d92xPgSiLtNgp1kS3j2d+x6eeNtavCrfc0');
  });

  it('is read back from the file the doorway writes one in, and is another each time', () => {
    const text = generatePrivateKeyText();

    const answerKey = parsePrivateKey(text);

    expect(text.startsWith('-----BEGIN OPENSSH PRIVATE KEY-----\n')).toBe(true);
    expect(text.endsWith('-----END OPENSSH PRIVATE KEY-----\n')).toBe(true);
    expect(answerKey.publicKey).toHaveLength(32);
    expect(parsePrivateKey(text).keyId).toBe(answerKey.keyId);
    expect(parsePrivateKey(generatePrivateKeyText()).keyId).not.toBe(answerKey.keyId);
  });

  it.each([
    ['a key under a passphrase', () => readSshFixture('encrypted_ed25519_key'), 'passphrase'],
    ['an RSA key', () => readSshFixture('host_rsa_key'), 'not an Ed25519 key'],
    ['a public key', () => readSshFixture('host_ed25519_key.pub'), 'not a private key'],
    ['nothing', () => '', 'not a private key'],
    [
      'a key in the form Node.js reads',
      () =>
        '-----BEGIN PRIVATE KEY-----\nMC4CAQAwBQYDK2VwBCIEIAABAgMEBQYHCAkKCwwNDg8QERITFBUWFxgZGhscHR4f\n-----END PRIVATE KEY-----\n',
      'not a private key',
    ],
    [
      'a key that is cut short',
      () => {
        const lines = readSshFixture('host_ed25519_key').trim().split('\n');
        return [lines[0], ...lines.slice(1, 3), lines.at(-1)].join('\n');
      },
      'cut short',
    ],
    [
      'a key whose two check values differ',
      () => {
        const lines = generatePrivateKeyText().trim().split('\n');
        const container = Buffer.from(lines.slice(1, -1).join(''), 'base64');
        // Before the padding, the comment and the seed come the public key, the key type and the two check values.
        const firstCheckOffset = container.length - 5 - 4 - 68 - 36 - 15 - 8;
        container[firstCheckOffset] = (container[firstCheckOffset] ?? 0) ^ 1;
        return [lines[0], container.toString('base64'), lines.at(-1)].join('\n');
      },
      'check value',
    ],
    [
      'a key whose halves are not one pair',
      () => {
        const lines = generatePrivateKeyText().trim().split('\n');
        const container = Buffer.from(lines.slice(1, -1).join(''), 'base64');
        // The file ends with the seed, the public key again, the length of an empty comment and five bytes of padding.
        const seedOffset = container.length - 5 - 4 - 32 - 32;
        container[seedOffset] = (container[seedOffset] ?? 0) ^ 1;
        return [lines[0], container.toString('base64'), lines.at(-1)].join('\n');
      },
      'not one pair',
    ],
  ])('is not read from %s', (_name, textOf, message) => {
    expect(() => parsePrivateKey(textOf())).toThrow(SshKeyError);
    expect(() => parsePrivateKey(textOf())).toThrow(message);
  });
});
