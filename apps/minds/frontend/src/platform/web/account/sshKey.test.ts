import { describe, expect, it } from "vitest";
import { base64ToBytes, bytesToBase64 } from "./secretbox";
import {
  generateKeypair,
  keypairFromSeed,
  opensshPrivateKeyPem,
  opensshPublicKeyLine,
  parseOpensshEd25519PrivateKeyPem,
  parseOpensshEd25519PublicKeyLine,
} from "./sshKey";

describe("a workspace's SSH key", () => {
  it("is a new key each time one is made", async () => {
    const first = await generateKeypair();
    const second = await generateKeypair();

    expect(first.seed).toHaveLength(32);
    expect(first.publicKey).toHaveLength(32);
    expect(bytesToBase64(first.seed)).not.toBe(bytesToBase64(second.seed));
  });

  it("reads back the key of a public key line it wrote, with or without a comment", async () => {
    const keypair = await keypairFromSeed(new Uint8Array(32).fill(7));

    for (const comment of ["", "imbue-studio-web"]) {
      const line = opensshPublicKeyLine(keypair.publicKey, comment);

      expect(bytesToBase64(parseOpensshEd25519PublicKeyLine(line))).toBe(
        bytesToBase64(keypair.publicKey),
      );
    }
  });

  it("refuses a public key line of another key type", () => {
    expect(() =>
      parseOpensshEd25519PublicKeyLine("ssh-rsa AAAAB3NzaC1yc2E"),
    ).toThrow(/ssh-ed25519/);
  });

  it("reads back the seed of a private key file it wrote", async () => {
    const seed = new Uint8Array(32).fill(11);
    const keypair = await keypairFromSeed(seed);

    const pem = opensshPrivateKeyPem(keypair, "imbue-studio-web");

    expect(bytesToBase64(parseOpensshEd25519PrivateKeyPem(pem))).toBe(
      bytesToBase64(seed),
    );
  });

  it("writes the private key as an openssh-key-v1 file", async () => {
    const keypair = await keypairFromSeed(new Uint8Array(32).fill(9));

    const pem = opensshPrivateKeyPem(keypair, "imbue-studio-web");

    expect(pem.startsWith("-----BEGIN OPENSSH PRIVATE KEY-----\n")).toBe(true);
    expect(pem.endsWith("-----END OPENSSH PRIVATE KEY-----\n")).toBe(true);
    const body = pem
      .split("\n")
      .filter((line) => !line.startsWith("-----"))
      .join("");
    expect(new TextDecoder().decode(base64ToBytes(body).slice(0, 15))).toBe(
      "openssh-key-v1\0",
    );
  });

  it("refuses a private key file that is not an unencrypted openssh key", () => {
    expect(() =>
      parseOpensshEd25519PrivateKeyPem(
        "-----BEGIN OPENSSH PRIVATE KEY-----\nbm90IGEga2V5IGF0IGFsbCwgbm90IGV2ZW4gY2xvc2U=\n-----END OPENSSH PRIVATE KEY-----\n",
      ),
    ).toThrow();
  });
});
