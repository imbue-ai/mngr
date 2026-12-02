import {
  createHash,
  createPrivateKey,
  createPublicKey,
  generateKeyPairSync,
  randomBytes,
  verify,
  type KeyObject,
} from 'node:crypto';
import { readFileSync } from 'node:fs';

import { DoorwayError } from '../errors.js';

/**
 * The SSH keys the signed listener works with: the Ed25519 public keys that
 * may sign a request, and the Ed25519 private key answers are signed with.
 * Both are in OpenSSH's own forms, which Node.js does not read.
 */

const KEY_TYPE = 'ssh-ed25519';
const KEY_LENGTH_BYTES = 32;
const SIGNATURE_LENGTH_BYTES = 64;
const CONTAINER_MAGIC = Buffer.from('openssh-key-v1\0', 'latin1');
const CONTAINER_BEGIN_LINE = '-----BEGIN OPENSSH PRIVATE KEY-----';
const CONTAINER_END_LINE = '-----END OPENSSH PRIVATE KEY-----';
const UNENCRYPTED = 'none';
const CHECK_LENGTH_BYTES = 4;
// The private section is padded to the block size of its cipher, which is 8 for a key that is not encrypted.
const PRIVATE_SECTION_BLOCK_BYTES = 8;
const CONTAINER_LINE_LENGTH = 70;
// What precedes the 32 bytes of an Ed25519 key in the two forms Node.js does read (RFC 8410).
const PKCS8_PREFIX = Buffer.from('302e020100300506032b657004220420', 'hex');
const SPKI_PREFIX = Buffer.from('302a300506032b6570032100', 'hex');

/**
 * A private key file cannot be read as the one kind of key the doorway signs
 * with. Its message holds nothing of the key.
 */
export class SshKeyError extends DoorwayError {}

/** The key answers are signed with. */
export interface AnswerKey {
  readonly privateKey: KeyObject;
  /** The 32 bytes of the public half. */
  readonly publicKey: Buffer;
  /** The public half's fingerprint, as a signature names its key. */
  readonly keyId: string;
}

function sshString(value: Buffer): Buffer {
  const length = Buffer.alloc(4);
  length.writeUInt32BE(value.length);
  return Buffer.concat([length, value]);
}

/** Reads SSH's length-prefixed strings from a buffer, one after another. */
class SshReader {
  private readonly bytes: Buffer;
  private offset = 0;

  constructor(bytes: Buffer) {
    this.bytes = bytes;
  }

  take(length: number): Buffer {
    if (this.offset + length > this.bytes.length) {
      throw new SshKeyError('The key is cut short.');
    }
    const value = this.bytes.subarray(this.offset, this.offset + length);
    this.offset += length;
    return value;
  }

  uint32(): number {
    return this.take(4).readUInt32BE();
  }

  string(): Buffer {
    return this.take(this.uint32());
  }
}

/** A public key in SSH's wire form: the key type, then the key. */
function wireFormOf(publicKey: Buffer): Buffer {
  return Buffer.concat([sshString(Buffer.from(KEY_TYPE, 'latin1')), sshString(publicKey)]);
}

/** The 32 bytes of the key a wire form holds, or null when it is not exactly one Ed25519 key. */
function publicKeyOfWireForm(wireForm: Buffer): Buffer | null {
  return wireForm.equals(wireFormOf(wireForm.subarray(wireForm.length - KEY_LENGTH_BYTES)))
    ? Buffer.from(wireForm.subarray(wireForm.length - KEY_LENGTH_BYTES))
    : null;
}

const SKIPPED_AFTER_KEY_LINE = ' \t\r\n';

/**
 * A line without what sshd skips after it. Walked back from the end: a
 * pattern anchored there is tried from every space of a long run, and a line
 * is also a header anyone who reaches the signed listener sends.
 */
function withoutSkippedTail(line: string): string {
  let end = line.length;
  while (end > 0 && SKIPPED_AFTER_KEY_LINE.includes(line.charAt(end - 1))) {
    end -= 1;
  }
  return line.slice(0, end);
}

/**
 * The 32 bytes of the key an `ssh-ed25519 <base64> [comment]` line holds, or
 * null for anything else: another key type, a key that is not one, or
 * anything before the key type.
 */
export function parsePublicKeyLine(line: string): Buffer | null {
  // What sshd skips around a line, and no other space: a line it reads no key on names none here.
  const [keyType, encoded] = withoutSkippedTail(line)
    .replace(/^[ \t]+/, '')
    .split(/[ \t]+/);
  if (keyType !== KEY_TYPE || encoded === undefined) {
    return null;
  }
  const wireForm = Buffer.from(encoded, 'base64');
  // Decoding skips what is not base64, so only the one spelling of a key is taken for it.
  return wireForm.toString('base64') === encoded ? publicKeyOfWireForm(wireForm) : null;
}

/** The line that names a public key, with no comment. */
export function publicKeyLineOf(publicKey: Buffer): string {
  return `${KEY_TYPE} ${wireFormOf(publicKey).toString('base64')}`;
}

/** A public key's OpenSSH SHA256 fingerprint. */
export function fingerprintOf(publicKey: Buffer): string {
  const digest = createHash('sha256').update(wireFormOf(publicKey)).digest('base64');
  return `SHA256:${digest.replace(/=+$/, '')}`;
}

/**
 * The keys of an `authorized_keys` file that may sign a request. A line
 * counts when it is `ssh-ed25519`, a key, and at most a comment. A line with
 * an option before the key type does not: sshd would confine such a key or
 * treat it as a certificate authority, and the doorway can do neither. No
 * other key type counts.
 */
export function readAuthorizedKeys(text: string): readonly Buffer[] {
  return text
    .split('\n')
    .map((line) => parsePublicKeyLine(line))
    .filter((publicKey) => publicKey !== null);
}

/** Whether a signature of 64 bytes is `publicKey`'s over `message`. */
export function verifyEd25519(publicKey: Buffer, message: Buffer, signature: Buffer): boolean {
  if (publicKey.length !== KEY_LENGTH_BYTES || signature.length !== SIGNATURE_LENGTH_BYTES) {
    return false;
  }
  const key = createPublicKey({ key: Buffer.concat([SPKI_PREFIX, publicKey]), format: 'der', type: 'spki' });
  // Ed25519 names no digest of its own to the call.
  return verify(null, message, key, signature);
}

function answerKeyOfSeed(seed: Buffer): AnswerKey {
  const privateKey = createPrivateKey({ key: Buffer.concat([PKCS8_PREFIX, seed]), format: 'der', type: 'pkcs8' });
  const publicKey = Buffer.from(
    createPublicKey(privateKey).export({ format: 'der', type: 'spki' }).subarray(SPKI_PREFIX.length)
  );
  return { privateKey, publicKey, keyId: fingerprintOf(publicKey) };
}

function containerBytesOf(text: string): Buffer {
  const lines = text
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line !== '');
  if (lines.at(0) !== CONTAINER_BEGIN_LINE || lines.at(-1) !== CONTAINER_END_LINE) {
    throw new SshKeyError('The file is not a private key in the OpenSSH format.');
  }
  const container = Buffer.from(lines.slice(1, -1).join(''), 'base64');
  if (!container.subarray(0, CONTAINER_MAGIC.length).equals(CONTAINER_MAGIC)) {
    throw new SshKeyError('The file is not a private key in the OpenSSH format.');
  }
  return container.subarray(CONTAINER_MAGIC.length);
}

/**
 * Read an unencrypted Ed25519 private key in the OpenSSH format
 * (`openssh-key-v1`), as `ssh-keygen -t ed25519` writes one. Throws
 * `SshKeyError` for a key under a passphrase, for any other key type, and
 * for a file that is not such a key.
 */
export function parsePrivateKey(text: string): AnswerKey {
  const container = new SshReader(containerBytesOf(text));
  const cipherName = container.string().toString('latin1');
  const kdfName = container.string().toString('latin1');
  container.string();
  if (cipherName !== UNENCRYPTED || kdfName !== UNENCRYPTED) {
    throw new SshKeyError('The private key is under a passphrase.');
  }
  if (container.uint32() !== 1) {
    throw new SshKeyError('The file does not hold exactly one private key.');
  }
  const statedPublicKey = publicKeyOfWireForm(container.string());
  if (statedPublicKey === null) {
    throw new SshKeyError('The private key is not an Ed25519 key.');
  }
  // The private section is a check value twice, the key type, the public key,
  // the seed followed by the public key, a comment, and padding.
  const section = new SshReader(container.string());
  if (!section.take(CHECK_LENGTH_BYTES).equals(section.take(CHECK_LENGTH_BYTES))) {
    throw new SshKeyError('The private key does not hold its check value twice.');
  }
  if (section.string().toString('latin1') !== KEY_TYPE) {
    throw new SshKeyError('The private key is not an Ed25519 key.');
  }
  const publicKey = section.string();
  const seedAndPublicKey = section.string();
  if (seedAndPublicKey.length !== 2 * KEY_LENGTH_BYTES) {
    throw new SshKeyError('The private key is not the length an Ed25519 key has.');
  }
  const answerKey = answerKeyOfSeed(Buffer.from(seedAndPublicKey.subarray(0, KEY_LENGTH_BYTES)));
  // A file whose halves disagree would have answers signed by a key other than the one it names.
  if (
    !answerKey.publicKey.equals(publicKey) ||
    !answerKey.publicKey.equals(statedPublicKey) ||
    !answerKey.publicKey.equals(seedAndPublicKey.subarray(KEY_LENGTH_BYTES))
  ) {
    throw new SshKeyError('The private key and the public key the file names are not one pair.');
  }
  return answerKey;
}

/** The text of a file, or null when there is no file or the doorway cannot read it. */
function readTextFile(path: string): string | null {
  try {
    return readFileSync(path, 'utf-8');
  } catch (error) {
    if (error instanceof Error && 'code' in error) {
      return null;
    }
    throw error;
  }
}

/** The keys of an `authorized_keys` file that may sign a request, which are none when the file cannot be read. */
export function readAuthorizedKeysFile(path: string): readonly Buffer[] {
  return readAuthorizedKeys(readTextFile(path) ?? '');
}

/** What a private key file was read as: its key, or why it holds none an answer can be signed with. */
export type PrivateKeyFileReading =
  | { readonly key: AnswerKey; readonly problem: null }
  | { readonly key: null; readonly problem: string };

/**
 * The key a file holds, or why it holds none: there is no file, it cannot be
 * read, or it is not an unencrypted Ed25519 private key in the OpenSSH format.
 */
export function inspectPrivateKeyFile(path: string): PrivateKeyFileReading {
  let text: string;
  try {
    text = readFileSync(path, 'utf-8');
  } catch (error) {
    if (error instanceof Error && 'code' in error) {
      return { key: null, problem: `${path} could not be read (${String(error.code)})` };
    }
    throw error;
  }
  try {
    return { key: parsePrivateKey(text), problem: null };
  } catch (error) {
    if (error instanceof SshKeyError) {
      return { key: null, problem: `${path}: ${error.message}` };
    }
    throw error;
  }
}

/** The key a file holds, or null when `inspectPrivateKeyFile` finds none. */
export function readPrivateKeyFile(path: string): AnswerKey | null {
  return inspectPrivateKeyFile(path).key;
}

/** The text of an unencrypted Ed25519 private key file in the OpenSSH format, for the key of `seed`. */
function formatPrivateKey(seed: Buffer, publicKey: Buffer): string {
  const checkValue = randomBytes(CHECK_LENGTH_BYTES);
  const section = Buffer.concat([
    checkValue,
    checkValue,
    sshString(Buffer.from(KEY_TYPE, 'latin1')),
    sshString(publicKey),
    sshString(Buffer.concat([seed, publicKey])),
    sshString(Buffer.alloc(0)),
  ]);
  const paddingLength =
    (PRIVATE_SECTION_BLOCK_BYTES - (section.length % PRIVATE_SECTION_BLOCK_BYTES)) % PRIVATE_SECTION_BLOCK_BYTES;
  // The padding is the bytes 1, 2, 3 and so on.
  const padding = Buffer.from(Array.from({ length: paddingLength }, (_unused, index) => index + 1));
  const unencrypted = Buffer.from(UNENCRYPTED, 'latin1');
  const oneKey = Buffer.alloc(4);
  oneKey.writeUInt32BE(1);
  const encoded = Buffer.concat([
    CONTAINER_MAGIC,
    sshString(unencrypted),
    sshString(unencrypted),
    sshString(Buffer.alloc(0)),
    oneKey,
    sshString(wireFormOf(publicKey)),
    sshString(Buffer.concat([section, padding])),
  ]).toString('base64');
  const lines = encoded.match(new RegExp(`.{1,${String(CONTAINER_LINE_LENGTH)}}`, 'g')) ?? [];
  return [CONTAINER_BEGIN_LINE, ...lines, CONTAINER_END_LINE, ''].join('\n');
}

/** The text of the file of a new Ed25519 private key, in the format `parsePrivateKey` reads. */
export function generatePrivateKeyText(): string {
  const { privateKey } = generateKeyPairSync('ed25519');
  const seed = Buffer.from(privateKey.export({ format: 'der', type: 'pkcs8' }).subarray(PKCS8_PREFIX.length));
  return formatPrivateKey(seed, answerKeyOfSeed(seed).publicKey);
}
