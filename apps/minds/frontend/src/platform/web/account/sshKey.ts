// A workspace's SSH key, made in the tab when the web creates a workspace.
// The public key line goes to the connector with the claim, which puts it in
// the machine's authorized_keys. The private key goes into the record's
// encrypted part in the container `ssh-keygen -t ed25519` writes, so a
// desktop that unlocks the account can lay it down as a file and reach the
// machine. `mngr` writes its own keys in the same container, and
// `secrets-encryption-cases.json` holds a key each side wrote for the other
// to read.
//
// The public key is derived with @noble/ed25519: WebCrypto has no call that
// answers the public key of a seed.

import * as ed from "@noble/ed25519";
import { base64ToBytes, bytesToBase64, randomBytes } from "./secretbox";

const KEY_TYPE = "ssh-ed25519";
const CONTAINER_MAGIC = "openssh-key-v1\0";
const UNENCRYPTED = "none";
const SEED_LENGTH_BYTES = 32;
const CHECK_LENGTH_BYTES = 4;
// The private section is padded to the block size of its cipher, which is 8
// for a key that is not encrypted.
const PRIVATE_SECTION_BLOCK_BYTES = 8;
const PEM_LINE_LENGTH = 70;

const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder();

export interface Ed25519Keypair {
  seed: Uint8Array;
  publicKey: Uint8Array;
}

export async function generateKeypair(): Promise<Ed25519Keypair> {
  return keypairFromSeed(randomBytes(SEED_LENGTH_BYTES));
}

export async function keypairFromSeed(
  seed: Uint8Array,
): Promise<Ed25519Keypair> {
  const publicKey = await ed.getPublicKeyAsync(seed);
  return { seed, publicKey };
}

function writeSshString(chunks: Uint8Array[], value: Uint8Array): void {
  const length = new Uint8Array(4);
  new DataView(length.buffer).setUint32(0, value.length);
  chunks.push(length, value);
}

function concatBytes(chunks: Uint8Array[]): Uint8Array {
  const total = chunks.reduce((sum, chunk) => sum + chunk.length, 0);
  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.length;
  }
  return merged;
}

/** A public key in SSH's wire form: the key type, then the key. */
export function sshWirePublicKey(publicKey: Uint8Array): Uint8Array {
  const chunks: Uint8Array[] = [];
  writeSshString(chunks, textEncoder.encode(KEY_TYPE));
  writeSshString(chunks, publicKey);
  return concatBytes(chunks);
}

/** The line an authorized_keys file or an `id_ed25519.pub` holds for a key. */
export function opensshPublicKeyLine(
  publicKey: Uint8Array,
  comment: string,
): string {
  const encoded = bytesToBase64(sshWirePublicKey(publicKey));
  return comment
    ? `${KEY_TYPE} ${encoded} ${comment}`
    : `${KEY_TYPE} ${encoded}`;
}

/** The raw 32-byte key of an `ssh-ed25519 AAAA... [comment]` line. */
export function parseOpensshEd25519PublicKeyLine(line: string): Uint8Array {
  const parts = line.trim().split(/\s+/);
  if (parts.length < 2 || parts[0] !== KEY_TYPE) {
    throw new Error("not an ssh-ed25519 public key line");
  }
  const wire = base64ToBytes(parts[1]);
  const view = new DataView(wire.buffer, wire.byteOffset, wire.byteLength);
  const typeLength = view.getUint32(0);
  const keyOffset = 4 + typeLength + 4;
  return wire.slice(keyOffset, keyOffset + 32);
}

/** A public key's OpenSSH SHA256 fingerprint. */
export async function sshFingerprint(publicKey: Uint8Array): Promise<string> {
  const digest = new Uint8Array(
    await crypto.subtle.digest(
      "SHA-256",
      sshWirePublicKey(publicKey) as BufferSource,
    ),
  );
  return `SHA256:${bytesToBase64(digest).replace(/=+$/, "")}`;
}

/** The keypair as an unencrypted `openssh-key-v1` private key file.
 * `checkBytes` appear twice in the container, so that a reader of an
 * encrypted key can tell a wrong passphrase; any value serves for a key that
 * is not encrypted, and only the shared cases give one. */
export function opensshPrivateKeyPem(
  keypair: Ed25519Keypair,
  comment: string,
  checkBytes: Uint8Array = randomBytes(CHECK_LENGTH_BYTES),
): string {
  if (checkBytes.length !== CHECK_LENGTH_BYTES) {
    throw new Error(
      `The check value of a private key is ${CHECK_LENGTH_BYTES} bytes, got ${checkBytes.length}`,
    );
  }
  const privateSection: Uint8Array[] = [checkBytes, checkBytes];
  writeSshString(privateSection, textEncoder.encode(KEY_TYPE));
  writeSshString(privateSection, keypair.publicKey);
  writeSshString(
    privateSection,
    concatBytes([keypair.seed, keypair.publicKey]),
  );
  writeSshString(privateSection, textEncoder.encode(comment));
  let privateBlob = concatBytes(privateSection);

  const padLength =
    (PRIVATE_SECTION_BLOCK_BYTES -
      (privateBlob.length % PRIVATE_SECTION_BLOCK_BYTES)) %
    PRIVATE_SECTION_BLOCK_BYTES;
  if (padLength > 0) {
    // The padding is the bytes 1, 2, 3, ...
    const padding = Uint8Array.from({ length: padLength }, (_, i) => i + 1);
    privateBlob = concatBytes([privateBlob, padding]);
  }

  const container: Uint8Array[] = [textEncoder.encode(CONTAINER_MAGIC)];
  writeSshString(container, textEncoder.encode(UNENCRYPTED));
  writeSshString(container, textEncoder.encode(UNENCRYPTED));
  writeSshString(container, new Uint8Array(0));
  const keyCount = new Uint8Array(4);
  new DataView(keyCount.buffer).setUint32(0, 1);
  container.push(keyCount);
  writeSshString(container, sshWirePublicKey(keypair.publicKey));
  writeSshString(container, privateBlob);

  const body = bytesToBase64(concatBytes(container));
  const wrapped =
    body.match(new RegExp(`.{1,${PEM_LINE_LENGTH}}`, "g"))?.join("\n") ?? body;
  return `-----BEGIN OPENSSH PRIVATE KEY-----\n${wrapped}\n-----END OPENSSH PRIVATE KEY-----\n`;
}

/** Reads SSH's length-prefixed strings from a buffer, one after another. */
class SshReader {
  private readonly view: DataView;

  constructor(
    private readonly bytes: Uint8Array,
    private offset: number,
  ) {
    this.view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  }

  uint32(): number {
    const value = this.view.getUint32(this.offset);
    this.offset += 4;
    return value;
  }

  string(): Uint8Array {
    const length = this.uint32();
    const value = this.bytes.slice(this.offset, this.offset + length);
    if (value.length !== length) {
      throw new Error("the openssh private key is cut short");
    }
    this.offset += length;
    return value;
  }
}

/** The 32-byte seed of an unencrypted `openssh-key-v1` private key file, as
 * this module and `mngr` write it. */
export function parseOpensshEd25519PrivateKeyPem(pem: string): Uint8Array {
  const body = pem
    .split("\n")
    .filter((line) => line.length > 0 && !line.startsWith("-----"))
    .join("");
  const container = base64ToBytes(body);
  const magic = textEncoder.encode(CONTAINER_MAGIC);
  if (!magic.every((byte, i) => container[i] === byte)) {
    throw new Error("not an openssh-key-v1 private key");
  }
  const reader = new SshReader(container, magic.length);
  const cipher = textDecoder.decode(reader.string());
  const kdf = textDecoder.decode(reader.string());
  reader.string();
  if (cipher !== UNENCRYPTED || kdf !== UNENCRYPTED) {
    throw new Error("the openssh private key is passphrase-protected");
  }
  const keyCount = reader.uint32();
  if (keyCount !== 1) {
    throw new Error(`expected one key in the container, found ${keyCount}`);
  }
  reader.string();
  // The private section is the check value twice, the key type, the public
  // key, the seed followed by the public key, the comment, and the padding.
  const privateReader = new SshReader(reader.string(), 2 * CHECK_LENGTH_BYTES);
  const keyType = textDecoder.decode(privateReader.string());
  if (keyType !== KEY_TYPE) {
    throw new Error(`expected an ssh-ed25519 key, found ${keyType}`);
  }
  privateReader.string();
  const seedAndPublic = privateReader.string();
  if (seedAndPublic.length !== 2 * SEED_LENGTH_BYTES) {
    throw new Error("malformed ed25519 private key section");
  }
  return seedAndPublic.slice(0, SEED_LENGTH_BYTES);
}
