import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

import { Aes256Gcm, CipherSuite, HkdfSha256 } from '@hpke/core';
import { DhkemX25519HkdfSha256 } from '@hpke/dhkem-x25519';
import { describe, expect, it } from 'vitest';

import { EnvelopeKey, pad, parseRequestEnvelope, unpad } from '../src/signed/envelope.js';
import {
  HPKE_SUITE_NAME,
  PADDING_LENGTH_PREFIX_BYTES,
  type AnswerEnvelope,
  type InnerAnswer,
  type InnerRequest,
  type RequestEnvelope,
} from '../src/signed/types.js';
import { padForTest, sealRequest, type SealedRequest } from './signedClient.js';
import { VECTORS_DIRECTORY } from './support.js';

/**
 * The envelope of the signed path, held to the cases of
 * `tests/vectors/signing/envelope.json`, which the web client's sender is
 * held to as well.
 *
 * Run with `UPDATE_SIGNING_VECTORS=1` this writes the computed members of
 * each case from its inputs.
 */

const ENVELOPE_CASES_PATH = join(VECTORS_DIRECTORY, 'signing', 'envelope.json');
const IS_UPDATING = process.env['UPDATE_SIGNING_VECTORS'] === '1';

interface EnvelopeCase {
  readonly name: string;
  readonly audience: string;
  readonly signer_key_id: string;
  readonly machine_private_key: string;
  readonly machine_public_key: string;
  readonly key_id: string;
  readonly sender_ephemeral_key_material: string;
  readonly inner_request: InnerRequest;
  readonly padded_request: string;
  readonly envelope: RequestEnvelope;
  readonly response_nonce: string;
  readonly inner_answer: InnerAnswer;
  readonly padded_answer: string;
  readonly answer: AnswerEnvelope;
}

/** How large the padded form of some number of bytes is. */
interface PaddingCase {
  readonly length: number;
  readonly padded_length: number;
}

interface EnvelopeCaseFile {
  readonly description: string;
  readonly padding: readonly PaddingCase[];
  readonly cases: readonly EnvelopeCase[];
}

const CASE_FILE = JSON.parse(readFileSync(ENVELOPE_CASES_PATH, 'utf-8')) as EnvelopeCaseFile;

function machineKeyOf(envelopeCase: EnvelopeCase): Promise<EnvelopeKey> {
  return EnvelopeKey.fromPrivateKeyBytes(Buffer.from(envelopeCase.machine_private_key, 'base64'));
}

/** Seal a case's inner request as a client does, to the key and with the randomness the case fixes. */
function sealCase(envelopeCase: EnvelopeCase, machineKey: EnvelopeKey): Promise<SealedRequest> {
  return sealRequest(envelopeCase.inner_request, {
    publicKey: machineKey.publicKey,
    keyId: machineKey.keyId,
    audience: envelopeCase.audience,
    signerKeyId: envelopeCase.signer_key_id,
    ephemeralKeyMaterial: Buffer.from(envelopeCase.sender_ephemeral_key_material, 'base64'),
  });
}

/** A case with its computed members as this build computes them from the others. */
async function computeCase(envelopeCase: EnvelopeCase): Promise<EnvelopeCase> {
  const machineKey = await machineKeyOf(envelopeCase);
  const sealed = await sealCase(envelopeCase, machineKey);
  const opened = await machineKey.open(sealed.envelope, envelopeCase.audience, envelopeCase.signer_key_id);
  if (opened === null) {
    throw new Error(`The doorway does not open the envelope of the case "${envelopeCase.name}".`);
  }
  const answer = opened.seal(envelopeCase.inner_answer, Buffer.from(envelopeCase.response_nonce, 'base64'));
  return {
    ...envelopeCase,
    machine_public_key: machineKey.publicKey,
    key_id: machineKey.keyId,
    padded_request: sealed.paddedRequest.toString('base64'),
    envelope: sealed.envelope,
    padded_answer: sealed.openAnswerPadded(answer).toString('base64'),
    answer,
  };
}

function hex(text: string): Buffer {
  return Buffer.from(text, 'hex');
}

describe('the suite of the envelope', () => {
  // The case of RFC 9180's test vectors for the base mode of DHKEM(X25519, HKDF-SHA256), HKDF-SHA256,
  // AES-256-GCM: test-vectors.json of github.com/cfrg/draft-irtf-cfrg-hpke at the commit the RFC cites.
  const VECTOR = {
    info: '4f6465206f6e2061204772656369616e2055726e',
    ikmE: '2cd7c601cefb3d42a62b04b7a9041494c06c7843818e0ce28a8f704ae7ab20f9',
    skRm: '497b4502664cfea5d5af0b39934dac72242a74f8480451e1aee7d6a53320333d',
    pkRm: '430f4b9859665145a6b1ba274024487bd66f03a2dd577d7753c68d7d7d00c00c',
    enc: '6c93e09869df3402d7bf231bf540fadd35cd56be14f97178f0954db94b7fc256',
    plaintext: '4265617574792069732074727574682c20747275746820626561757479',
    encryptions: [
      {
        aad: '436f756e742d30',
        ciphertext: 'e5d84cd531cfb583096e7cfa9641bd3079cf3a91cda813c52deb5f512be9931980a41de125a925cdad859d5b7a',
      },
      {
        aad: '436f756e742d31',
        ciphertext: '2c43aff25343fdbff864506f0818b9d87df84ea01b1a2144d23b4d40c26bf655fdf197fe40297a8aebeed5cc2d',
      },
    ],
    exporterContext: '54657374436f6e74657874',
    exportedValue: '7c5ded445732c14fe09727d29b4251c0fd38455fe8440571e687f0886aac94d2',
  };

  it('is the one RFC 9180 publishes its test vector for', async () => {
    const suite = new CipherSuite({ kem: new DhkemX25519HkdfSha256(), kdf: new HkdfSha256(), aead: new Aes256Gcm() });

    const sender = await suite.createSenderContext({
      recipientPublicKey: await suite.kem.deserializePublicKey(hex(VECTOR.pkRm)),
      info: hex(VECTOR.info),
      ekm: hex(VECTOR.ikmE),
    });
    const recipient = await suite.createRecipientContext({
      recipientKey: await suite.kem.deserializePrivateKey(hex(VECTOR.skRm)),
      enc: hex(VECTOR.enc),
      info: hex(VECTOR.info),
    });

    expect(HPKE_SUITE_NAME).toBe('DHKEM-X25519-HKDF-SHA256/HKDF-SHA256/AES-256-GCM');
    expect(Buffer.from(sender.enc).toString('hex')).toBe(VECTOR.enc);
    for (const encryption of VECTOR.encryptions) {
      const sealed = Buffer.from(await sender.seal(hex(VECTOR.plaintext), hex(encryption.aad)));
      expect(sealed.toString('hex')).toBe(encryption.ciphertext);
      const opened = Buffer.from(await recipient.open(hex(encryption.ciphertext), hex(encryption.aad)));
      expect(opened.toString('hex')).toBe(VECTOR.plaintext);
    }
    for (const context of [sender, recipient]) {
      const exported = Buffer.from(await context.export(hex(VECTOR.exporterContext), 32));
      expect(exported.toString('hex')).toBe(VECTOR.exportedValue);
    }
  });

  it('derives the public half of a key as the vector has it', async () => {
    const machineKey = await EnvelopeKey.fromPrivateKeyBytes(hex(VECTOR.skRm));

    expect(Buffer.from(machineKey.publicKey, 'base64').toString('hex')).toBe(VECTOR.pkRm);
    expect(machineKey.keyId).toMatch(/^[0-9a-f]{16}$/);
  });
});

describe('the padding', () => {
  it.each([
    [0, 1024],
    [1, 1024],
    [1020, 1024],
    [1021, 2048],
    [2044, 2048],
    [2045, 4096],
    [32_764, 32_768],
    [32_765, 65_536],
    [65_532, 65_536],
    // Above 64 KiB a size is the next multiple of 64 KiB, where doubling would give 128, 256 and 512 KiB.
    [65_533, 131_072],
    [131_068, 131_072],
    [131_069, 196_608],
    [196_605, 262_144],
    [262_141, 327_680],
    [6_000_000, 6_029_312],
  ])('pads %d bytes to %d, and reads them back', (length, paddedLength) => {
    const bytes = Buffer.alloc(length, 0x61);

    const padded = pad(bytes);

    expect(padded.length).toBe(paddedLength);
    expect(padded.equals(padForTest(bytes))).toBe(true);
    expect(unpad(padded)?.equals(bytes)).toBe(true);
  });

  it('reads nothing from bytes that are not a padded form', () => {
    const padded = pad(Buffer.from('some bytes'));
    const withLaterByteSet = Buffer.from(padded);
    withLaterByteSet[100] = 1;
    const withLongerLength = Buffer.from(padded);
    withLongerLength.writeUInt32BE(2000);
    // The padded form of these bytes is 1 KiB, so 2 KiB of them is not it.
    const paddedTooFar = Buffer.concat([padded, Buffer.alloc(1024)]);

    expect(unpad(withLaterByteSet)).toBeNull();
    expect(unpad(withLongerLength)).toBeNull();
    expect(unpad(paddedTooFar)).toBeNull();
    expect(unpad(padded.subarray(0, 1000))).toBeNull();
    expect(unpad(Buffer.alloc(0))).toBeNull();
    expect(unpad(Buffer.alloc(1500))).toBeNull();
  });

  it('reads nothing from bytes above 64 KiB that were padded by doubling', () => {
    const bytes = Buffer.alloc(140_000, 0x61);
    const padded = pad(bytes);
    const doubled = Buffer.concat([padded, Buffer.alloc(262_144 - padded.length)]);
    const withLaterByteSet = Buffer.from(padded);
    withLaterByteSet[padded.length - 1] = 1;

    expect(padded.length).toBe(196_608);
    expect(unpad(doubled)).toBeNull();
    expect(unpad(withLaterByteSet)).toBeNull();
    expect(unpad(padded.subarray(0, 131_072))).toBeNull();
  });

  it.each(CASE_FILE.padding)('pads $length bytes to $padded_length, as every client does', (paddingCase) => {
    const bytes = Buffer.alloc(paddingCase.length, 0x61);

    const padded = pad(bytes);

    expect(padded.length).toBe(paddingCase.padded_length);
    expect(padded.readUInt32BE()).toBe(paddingCase.length);
    expect(padded.subarray(PADDING_LENGTH_PREFIX_BYTES + paddingCase.length).every((byte) => byte === 0)).toBe(true);
    expect(padForTest(bytes).equals(padded)).toBe(true);
  });

  it('holds a case of the sizes on each side of 64 KiB, and of the first size doubling would not give', () => {
    const paddedLengths = CASE_FILE.padding.map((paddingCase) => paddingCase.padded_length);

    expect(paddedLengths).toContain(32_768);
    expect(paddedLengths).toContain(65_536);
    expect(paddedLengths).toContain(131_072);
    expect(paddedLengths).toContain(196_608);
  });
});

describe('the envelope cases', () => {
  it('are written from their inputs when asked to', async () => {
    if (!IS_UPDATING) {
      return;
    }
    const cases: EnvelopeCase[] = [];
    for (const envelopeCase of CASE_FILE.cases) {
      cases.push(await computeCase(envelopeCase));
    }
    writeFileSync(ENVELOPE_CASES_PATH, `${JSON.stringify({ ...CASE_FILE, cases }, null, 2)}\n`);
  });
});

describe.skipIf(IS_UPDATING)('the envelope answers each case', () => {
  it('name each case once, and hold the ones every client is held to', () => {
    const names = CASE_FILE.cases.map((envelopeCase) => envelopeCase.name);
    const paddedSizes = CASE_FILE.cases.map(
      (envelopeCase) => Buffer.from(envelopeCase.padded_request, 'base64').length
    );

    expect(new Set(names).size).toBe(names.length);
    expect(CASE_FILE.cases.some((envelopeCase) => envelopeCase.inner_request.body === null)).toBe(true);
    expect(CASE_FILE.cases.some((envelopeCase) => envelopeCase.inner_answer.status >= 400)).toBe(true);
    expect(paddedSizes).toContain(1024);
    expect(paddedSizes).toContain(4096);
    expect(paddedSizes).toContain(131_072);
  });

  it.each(CASE_FILE.cases)('$name', async (envelopeCase) => {
    const machineKey = await machineKeyOf(envelopeCase);

    const opened = await machineKey.open(envelopeCase.envelope, envelopeCase.audience, envelopeCase.signer_key_id);
    const answer = opened?.seal(envelopeCase.inner_answer, Buffer.from(envelopeCase.response_nonce, 'base64'));

    expect(machineKey.publicKey).toBe(envelopeCase.machine_public_key);
    expect(machineKey.keyId).toBe(envelopeCase.key_id);
    expect(envelopeCase.envelope.key_id).toBe(envelopeCase.key_id);
    expect(opened?.inner).toEqual(envelopeCase.inner_request);
    expect(answer).toEqual(envelopeCase.answer);
    // What a client makes of the same inputs, and of the answer the case holds.
    const sealed = await sealCase(envelopeCase, machineKey);
    expect(sealed.paddedRequest.toString('base64')).toBe(envelopeCase.padded_request);
    expect(sealed.envelope).toEqual(envelopeCase.envelope);
    expect(sealed.openAnswerPadded(envelopeCase.answer).toString('base64')).toBe(envelopeCase.padded_answer);
    expect(sealed.openAnswer(envelopeCase.answer)).toEqual(envelopeCase.inner_answer);
    expect(pad(Buffer.from(JSON.stringify(envelopeCase.inner_answer), 'utf-8')).toString('base64')).toBe(
      envelopeCase.padded_answer
    );
  });
});

describe('opening an envelope', () => {
  const AUDIENCE = 'vm:host-51c0';
  const SIGNER_KEY_ID = 'SHA256:a-signer';
  const INNER: InnerRequest = { method: 'GET', path: '/doorway/v1/snapshot', body: null };

  async function sealFor(machineKey: EnvelopeKey, overrides: { audience?: string; signerKeyId?: string } = {}) {
    return sealRequest(INNER, {
      publicKey: machineKey.publicKey,
      keyId: machineKey.keyId,
      audience: overrides.audience ?? AUDIENCE,
      signerKeyId: overrides.signerKeyId ?? SIGNER_KEY_ID,
    });
  }

  it('opens one sealed to its key for its audience and its signer, and seals an answer only that request opens', async () => {
    const machineKey = await EnvelopeKey.generate();
    const sealed = await sealFor(machineKey);
    const other = await sealFor(machineKey);

    const opened = await machineKey.open(sealed.envelope, AUDIENCE, SIGNER_KEY_ID);
    const answer = opened!.seal({ status: 200, body: { is_fine: true } });
    const again = opened!.seal({ status: 200, body: { is_fine: true } });

    expect(opened!.inner).toEqual(INNER);
    expect(sealed.openAnswer(answer)).toEqual({ status: 200, body: { is_fine: true } });
    expect(Buffer.from(answer.nonce, 'base64').length).toBe(32);
    expect(again.nonce).not.toBe(answer.nonce);
    expect(again.ciphertext).not.toBe(answer.ciphertext);
    expect(() => other.openAnswer(answer)).toThrow();
  });

  it('opens nothing sealed for another audience, for another signer, or to another key', async () => {
    const machineKey = await EnvelopeKey.generate();
    const otherKey = await EnvelopeKey.generate();
    const sealed = await sealFor(machineKey);

    expect(await machineKey.open(sealed.envelope, 'vm:host-other', SIGNER_KEY_ID)).toBeNull();
    expect(await machineKey.open(sealed.envelope, AUDIENCE, 'SHA256:another-signer')).toBeNull();
    expect(await otherKey.open(sealed.envelope, AUDIENCE, SIGNER_KEY_ID)).toBeNull();
    expect(machineKey.keyId).not.toBe(otherKey.keyId);
  });

  it('opens nothing whose members are not what an envelope holds', async () => {
    const machineKey = await EnvelopeKey.generate();
    const { envelope } = await sealFor(machineKey);
    const open = (changed: Partial<RequestEnvelope>) =>
      machineKey.open({ ...envelope, ...changed }, AUDIENCE, SIGNER_KEY_ID);
    const flipped = Buffer.from(envelope.ciphertext, 'base64');
    flipped[10] = (flipped[10] ?? 0) ^ 1;

    expect(await open({ enc: 'not base64!' })).toBeNull();
    expect(await open({ enc: Buffer.alloc(31).toString('base64') })).toBeNull();
    expect(await open({ enc: Buffer.alloc(32).toString('base64') })).toBeNull();
    expect(await open({ ciphertext: '' })).toBeNull();
    expect(await open({ ciphertext: `${envelope.ciphertext} ` })).toBeNull();
    expect(await open({ ciphertext: flipped.toString('base64') })).toBeNull();
    expect(await open({})).not.toBeNull();
  });

  it.each([
    ['bytes that are not padded', Buffer.from(JSON.stringify(INNER))],
    ['a padded text that is not JSON', pad(Buffer.from('not json'))],
    ['a padded list', pad(Buffer.from('[]'))],
    ['a request with no body member', pad(Buffer.from(JSON.stringify({ method: 'GET', path: '/doorway/v1/status' })))],
    ['a method that is neither', pad(Buffer.from(JSON.stringify({ ...INNER, method: 'DELETE' })))],
    ['a path that is no text', pad(Buffer.from(JSON.stringify({ ...INNER, path: 7 })))],
    ['a body that is a list', pad(Buffer.from(JSON.stringify({ ...INNER, body: [] })))],
    ['a body that is a text', pad(Buffer.from(JSON.stringify({ ...INNER, body: '{}' })))],
    ['a member too many', pad(Buffer.from(JSON.stringify({ ...INNER, host: 'host-1' })))],
  ])('opens nothing whose plaintext is %s', async (_name, plaintext) => {
    const machineKey = await EnvelopeKey.generate();
    const sealed = await sealRequest(INNER, {
      publicKey: machineKey.publicKey,
      keyId: machineKey.keyId,
      audience: AUDIENCE,
      signerKeyId: SIGNER_KEY_ID,
      plaintext,
    });

    expect(await machineKey.open(sealed.envelope, AUDIENCE, SIGNER_KEY_ID)).toBeNull();
  });

  it.each([
    ['', false],
    ['not json', false],
    ['[]', false],
    ['{"key_id":"a","enc":"b"}', false],
    ['{"key_id":"a","enc":"b","ciphertext":7}', false],
    ['{"key_id":"a","enc":"b","ciphertext":"c","more":"d"}', false],
    ['{"key_id":"a","enc":"b","ciphertext":"c"}', true],
  ])('reads the body %j as an envelope: %s', (text, isEnvelope) => {
    expect(parseRequestEnvelope(text) !== null).toBe(isEnvelope);
  });
});
