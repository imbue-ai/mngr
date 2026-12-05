// A record's encrypted part, and the OpenSSH private key it carries, against
// secrets-encryption-cases.json: what Python wrote is read here, and what is
// written here is what the file holds for Python to read
// (imbue/minds/desktop_client/test_secrets_encryption_cases.py).

import { describe, expect, it } from "vitest";
import cases from "../../../../secrets-encryption-cases.json";
import { applySecretsActions } from "./recordChanges";
import {
  decryptRecordSecrets,
  encryptRecordSecrets,
  isRecordPartSealedFor,
  providerKindSealedIn,
  recordPartSealedFor,
  serializeRecordSecrets,
  UnreadableRecordSecretsError,
  withoutSealedFor,
} from "./recordSecrets";
import type { RecordSecrets } from "./recordSecrets";
import { aeadEncrypt, base64ToBytes, bytesToBase64 } from "./secretbox";
import {
  keypairFromSeed,
  opensshPrivateKeyPem,
  opensshPublicKeyLine,
  parseOpensshEd25519PrivateKeyPem,
} from "./sshKey";

const DEK = base64ToBytes(cases.bundle.dek_b64);
const FROM_PYTHON = cases.ssh_key.written_by_python;
const FROM_TYPESCRIPT = cases.ssh_key.written_by_typescript;

describe("the text of an encrypted part", () => {
  it("is what Python writes for payload format 1", () => {
    const serialized = serializeRecordSecrets({
      ssh_private_key:
        "-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n-----END OPENSSH PRIVATE KEY-----\n",
      restic_env: "export RESTIC_REPOSITORY=s3:endpoint/bucket\n",
      payload_format: 1,
      ssh_known_hosts: null,
    });

    expect(serialized).toBe(cases.secrets.plaintext);
  });

  it("is what Python writes for payload format 2: keys sorted at every depth and nothing outside ASCII", () => {
    expect(serializeRecordSecrets(FROM_PYTHON.secrets)).toBe(
      FROM_PYTHON.plaintext,
    );
  });

  it("sorts keys as text and not as numbers, and escapes the delete character as Python does", () => {
    expect(
      serializeRecordSecrets({ "10": "\u007f", "9": [{ b: 1, a: null }] }),
    ).toBe('{"10":"\\u007f","9":[{"a":null,"b":1}]}');
  });
});

describe("a record's encrypted part", () => {
  it("is read back with every field it was written with, the ones no build knows included", async () => {
    const secrets = {
      payload_format: 7,
      restic_env: null,
      from_a_newer_client: { kept: [1, "two"] },
    };

    const encrypted = await encryptRecordSecrets(DEK, secrets);

    expect(await decryptRecordSecrets(DEK, encrypted)).toStrictEqual(secrets);
  });

  it("cannot be read with another key", async () => {
    const otherKey = new Uint8Array(32).fill(1);

    await expect(
      decryptRecordSecrets(otherKey, FROM_PYTHON.blob_b64),
    ).rejects.toBeInstanceOf(UnreadableRecordSecretsError);
  });

  it("cannot be read when it is not a JSON object", async () => {
    const list = bytesToBase64(
      await aeadEncrypt(DEK, new TextEncoder().encode("[1,2]")),
    );
    const text = bytesToBase64(
      await aeadEncrypt(DEK, new TextEncoder().encode("not json")),
    );

    await expect(decryptRecordSecrets(DEK, list)).rejects.toBeInstanceOf(
      UnreadableRecordSecretsError,
    );
    await expect(decryptRecordSecrets(DEK, text)).rejects.toBeInstanceOf(
      UnreadableRecordSecretsError,
    );
  });
});

describe("the OpenSSH private key a record carries", () => {
  it("is read from an encrypted part the desktop wrote, as the key mngr made", async () => {
    const secrets = await decryptRecordSecrets(DEK, FROM_PYTHON.blob_b64);

    expect(secrets).toStrictEqual(FROM_PYTHON.secrets);
    expect(secrets["ssh_private_key"]).toBe(FROM_PYTHON.private_key);
    const seed = parseOpensshEd25519PrivateKeyPem(FROM_PYTHON.private_key);
    expect(bytesToBase64(seed)).toBe(cases.ssh_key.seed_b64);
    const keypair = await keypairFromSeed(seed);
    expect(opensshPublicKeyLine(keypair.publicKey, "")).toBe(
      cases.ssh_key.public_key_line,
    );
  });

  it("is written as the key file the cases hold for Python to read", async () => {
    const keypair = await keypairFromSeed(
      base64ToBytes(cases.ssh_key.seed_b64),
    );

    const privateKey = opensshPrivateKeyPem(
      keypair,
      FROM_TYPESCRIPT.comment,
      base64ToBytes(FROM_TYPESCRIPT.check_b64),
    );

    expect(privateKey).toBe(FROM_TYPESCRIPT.private_key);
    expect(opensshPublicKeyLine(keypair.publicKey, "")).toBe(
      cases.ssh_key.public_key_line,
    );
  });

  it("is written into the encrypted part the cases hold for Python to read", async () => {
    const secrets = applySecretsActions(null, [
      { action: "SET_SSH_KEY", ssh_private_key: FROM_TYPESCRIPT.private_key },
      {
        action: "SET_BACKUP_CREDENTIALS",
        restic_env: FROM_TYPESCRIPT.secrets.restic_env,
      },
    ]);

    const plaintext = serializeRecordSecrets(secrets);
    const blob = await aeadEncrypt(
      DEK,
      new TextEncoder().encode(plaintext),
      base64ToBytes(FROM_TYPESCRIPT.nonce_b64),
    );

    expect(secrets).toStrictEqual(FROM_TYPESCRIPT.secrets);
    expect(plaintext).toBe(FROM_TYPESCRIPT.plaintext);
    expect(bytesToBase64(blob)).toBe(FROM_TYPESCRIPT.blob_b64);
  });
});

describe("the record a part names itself as sealed for", () => {
  interface WrittenCase {
    name: string;
    secrets: RecordSecrets;
    user_id: string;
    workspace_id: string | null;
    provider_kind: string;
    expect: RecordSecrets;
  }
  interface ReadCase {
    name: string;
    secrets: RecordSecrets;
    user_id: string;
    workspace_id: string;
    is_sealed_for_the_record: boolean;
  }
  const WRITTEN = cases.sealed_for.written as unknown as WrittenCase[];
  const READ = cases.sealed_for.read as unknown as ReadCase[];

  it.each(WRITTEN)("is written as its shared case expects: $name", (written) => {
    expect(
      recordPartSealedFor(
        written.secrets,
        written.user_id,
        written.workspace_id,
        written.provider_kind,
      ),
    ).toStrictEqual(written.expect);
  });

  it.each(READ)("is judged as its shared case expects: $name", (read) => {
    expect(
      isRecordPartSealedFor(read.secrets, read.user_id, read.workspace_id),
    ).toBe(read.is_sealed_for_the_record);
  });

  it("is text the desktop reads the same: the part is serialized with its keys sorted, the record it names included", () => {
    const [written] = WRITTEN;

    expect(JSON.parse(serializeRecordSecrets(written.expect))).toStrictEqual(
      written.expect,
    );
  });

  it("is left out of a part's own contents, and names the provider the part was first sealed for", () => {
    const sealed = recordPartSealedFor(
      { payload_format: 1, restic_env: "x" },
      "user-1",
      "agent-1",
      "docker",
    );

    expect(withoutSealedFor(sealed)).toStrictEqual({
      payload_format: 1,
      restic_env: "x",
    });
    expect(providerKindSealedIn(sealed)).toBe("docker");
    expect(providerKindSealedIn({ payload_format: 1 })).toBeNull();
  });
});
