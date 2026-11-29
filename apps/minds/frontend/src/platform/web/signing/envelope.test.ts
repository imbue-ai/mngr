// The envelope against a published test vector of RFC 9180 for its suite,
// against the cases the doorway's own implementation is held to
// (libs/doorway/tests/vectors/signing/envelope.json), and against a machine
// of the test's own.

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { Aes256Gcm, CipherSuite, HkdfSha256 } from "@hpke/core";
import { DhkemX25519HkdfSha256 } from "@hpke/dhkem-x25519";
import { describe, expect, it } from "vitest";
import { base64ToBytes, bytesToBase64 } from "../account/secretbox";
import type {
  AnswerEnvelope,
  InnerAnswer,
  InnerRequest,
  RequestEnvelope,
} from "./contract";
import { PADDING_FIRST_SIZE_BYTES } from "./contract";
import {
  UnreadableAnswerError,
  innerRequestBytes,
  pad,
  requestInfo,
  sealRequest,
  unpad,
} from "./envelope";
import {
  machineEncryptionKeys,
  openRequestAsMachine,
} from "./machineEnvelope.testing";

function bytesOfHex(hex: string): Uint8Array {
  return Uint8Array.from(hex.match(/../g) ?? [], (pair) => parseInt(pair, 16));
}

/** Whether two runs of bytes are the same, told without comparing them
 * element by element in the test's own matcher, which is slow for a large run. */
function isSameBytes(left: Uint8Array, right: Uint8Array): boolean {
  return Buffer.from(left).equals(Buffer.from(right));
}

function hexOf(bytes: ArrayBuffer | Uint8Array): string {
  return Array.from(new Uint8Array(bytes), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
}

// The base-mode vector for DHKEM(X25519, HKDF-SHA256), HKDF-SHA256 and
// AES-256-GCM of the test vectors RFC 9180 publishes
// (github.com/cfrg/draft-irtf-cfrg-hpke, test-vectors.json: mode 0, kem_id
// 32, kdf_id 1, aead_id 2).
const RFC_9180_VECTOR = {
  info: "4f6465206f6e2061204772656369616e2055726e",
  ikmE: "2cd7c601cefb3d42a62b04b7a9041494c06c7843818e0ce28a8f704ae7ab20f9",
  skRm: "497b4502664cfea5d5af0b39934dac72242a74f8480451e1aee7d6a53320333d",
  pkRm: "430f4b9859665145a6b1ba274024487bd66f03a2dd577d7753c68d7d7d00c00c",
  enc: "6c93e09869df3402d7bf231bf540fadd35cd56be14f97178f0954db94b7fc256",
  aad: "436f756e742d30",
  pt: "4265617574792069732074727574682c20747275746820626561757479",
  ct: "e5d84cd531cfb583096e7cfa9641bd3079cf3a91cda813c52deb5f512be9931980a41de125a925cdad859d5b7a",
  exporterContext: "54657374436f6e74657874",
  exportedValue:
    "7c5ded445732c14fe09727d29b4251c0fd38455fe8440571e687f0886aac94d2",
};

describe("the suite, through the library", () => {
  it("seals, opens and exports as RFC 9180's published vector does", async () => {
    const suite = new CipherSuite({
      kem: new DhkemX25519HkdfSha256(),
      kdf: new HkdfSha256(),
      aead: new Aes256Gcm(),
    });
    const info = bytesOfHex(RFC_9180_VECTOR.info);

    const sender = await suite.createSenderContext({
      recipientPublicKey: await suite.kem.deserializePublicKey(
        bytesOfHex(RFC_9180_VECTOR.pkRm),
      ),
      info,
      ekm: bytesOfHex(RFC_9180_VECTOR.ikmE),
    });
    const sealed = await sender.seal(
      bytesOfHex(RFC_9180_VECTOR.pt),
      bytesOfHex(RFC_9180_VECTOR.aad),
    );
    const exported = await sender.export(
      bytesOfHex(RFC_9180_VECTOR.exporterContext),
      32,
    );
    const recipient = await suite.createRecipientContext({
      recipientKey: await suite.kem.deserializePrivateKey(
        bytesOfHex(RFC_9180_VECTOR.skRm),
      ),
      enc: sender.enc,
      info,
    });
    const opened = await recipient.open(
      sealed,
      bytesOfHex(RFC_9180_VECTOR.aad),
    );

    expect(hexOf(sender.enc)).toBe(RFC_9180_VECTOR.enc);
    expect(hexOf(sealed)).toBe(RFC_9180_VECTOR.ct);
    expect(hexOf(exported)).toBe(RFC_9180_VECTOR.exportedValue);
    expect(hexOf(opened)).toBe(RFC_9180_VECTOR.pt);
  });
});

describe("the padding", () => {
  it.each([
    { length: 0, size: 1024 },
    { length: 1, size: 1024 },
    { length: 1020, size: 1024 },
    { length: 1021, size: 2048 },
    { length: 2044, size: 2048 },
    { length: 2045, size: 4096 },
    { length: 32_765, size: 65_536 },
    { length: 65_532, size: 65_536 },
    // Above 64 KiB a size is the next multiple of 64 KiB, where doubling
    // would give 128, 256 and 512 KiB.
    { length: 65_533, size: 131_072 },
    { length: 70_000, size: 131_072 },
    { length: 131_069, size: 196_608 },
    { length: 196_605, size: 262_144 },
    { length: 262_141, size: 327_680 },
  ])("pads $length bytes to $size", ({ length, size }) => {
    const bytes = new Uint8Array(length).fill(7);

    const padded = pad(bytes);

    expect(padded.length).toBe(size);
    expect(new DataView(padded.buffer).getUint32(0)).toBe(length);
    expect(
      isSameBytes(padded.slice(4 + length), new Uint8Array(size - 4 - length)),
    ).toBe(true);
    expect(isSameBytes(unpad(padded), bytes)).toBe(true);
  });

  it("begins at the contract's first size", () => {
    expect(pad(new Uint8Array(0)).length).toBe(PADDING_FIRST_SIZE_BYTES);
  });

  it.each([
    { name: "that is cut short", padded: new Uint8Array(3) },
    {
      name: "that names more bytes than it holds",
      padded: Uint8Array.from([0, 0, 4, 1, ...new Uint8Array(1020)]),
    },
  ])("refuses a padded form $name", ({ padded }) => {
    expect(() => unpad(padded)).toThrow(UnreadableAnswerError);
  });

  it("reads an answer above 64 KiB that a doorway of an earlier build padded by doubling", () => {
    const bytes = new Uint8Array(140_000).fill(7);
    const doubled = new Uint8Array(262_144);
    doubled.set(pad(bytes));

    expect(pad(bytes).length).toBe(196_608);
    expect(isSameBytes(unpad(doubled), bytes)).toBe(true);
  });

  it.each([
    {
      name: "of a size between the two that hold its bytes",
      size: 196_608 + 1024,
    },
    { name: "of a larger size than either", size: 327_680 },
    {
      name: "of a smaller multiple of 64 KiB than holds its bytes",
      size: 131_072,
    },
  ])("refuses an answer above 64 KiB $name", ({ size }) => {
    const padded = new Uint8Array(size);
    padded.set(pad(new Uint8Array(140_000).fill(7)).slice(0, size));

    expect(() => unpad(padded)).toThrow(UnreadableAnswerError);
  });

  it("refuses a padded form of a size that is not the one that holds its bytes", () => {
    const padded = new Uint8Array(2048);
    padded.set(pad(new Uint8Array(10).fill(7)));

    expect(() => unpad(padded)).toThrow(UnreadableAnswerError);
  });
});

/** One case of the doorway's cases of the envelope. */
interface EnvelopeCase {
  name: string;
  audience: string;
  signer_key_id: string;
  machine_private_key: string;
  machine_public_key: string;
  key_id: string;
  sender_ephemeral_key_material: string;
  inner_request: InnerRequest;
  padded_request: string;
  envelope: RequestEnvelope;
  response_nonce: string;
  inner_answer: InnerAnswer;
  padded_answer: string;
  answer: AnswerEnvelope;
}

const CASES_PATH = fileURLToPath(
  new URL(
    "../../../../../../../libs/doorway/tests/vectors/signing/envelope.json",
    import.meta.url,
  ),
);

const CASE_FILE = JSON.parse(readFileSync(CASES_PATH, "utf-8")) as {
  padding: { length: number; padded_length: number }[];
  cases: EnvelopeCase[];
};

const CASES = CASE_FILE.cases;

describe("the doorway's cases of the padding", () => {
  it("holds a size on each side of 64 KiB, and the first that doubling would not give", () => {
    const sizes = CASE_FILE.padding.map((each) => each.padded_length);

    expect(sizes).toContain(65_536);
    expect(sizes).toContain(131_072);
    expect(sizes).toContain(196_608);
  });

  it.each(CASE_FILE.padding)(
    "pads $length bytes to $padded_length",
    ({ length, padded_length: paddedLength }) => {
      const padded = pad(new Uint8Array(length).fill(7));

      expect(padded.length).toBe(paddedLength);
      expect(unpad(padded).length).toBe(length);
    },
  );
});

describe("the doorway's cases of the envelope", () => {
  const cases = CASES;

  it("holds at least one case, and one whose request is above 64 KiB once padded", () => {
    expect(cases.length).toBeGreaterThan(0);
    expect(
      cases.some(
        (testCase) => base64ToBytes(testCase.padded_request).length > 65_536,
      ),
    ).toBe(true);
  });

  it.each(cases)(
    "$name: the inner request pads to the case's bytes",
    (testCase) => {
      expect(
        bytesToBase64(pad(innerRequestBytes(testCase.inner_request))),
      ).toBe(testCase.padded_request);
    },
  );

  it.each(cases)(
    "$name: the inner request seals to the case's envelope",
    async (testCase) => {
      const sealed = await sealRequest(
        testCase.inner_request,
        {
          keyId: testCase.key_id,
          publicKey: base64ToBytes(testCase.machine_public_key),
        },
        {
          audience: testCase.audience,
          signerKeyId: testCase.signer_key_id,
          ephemeralKeyMaterial: base64ToBytes(
            testCase.sender_ephemeral_key_material,
          ),
        },
      );

      expect(sealed.envelope).toEqual(testCase.envelope);
    },
  );

  it.each(cases)(
    "$name: the answer opens to the case's inner answer",
    async (testCase) => {
      const sealed = await sealRequest(
        testCase.inner_request,
        {
          keyId: testCase.key_id,
          publicKey: base64ToBytes(testCase.machine_public_key),
        },
        {
          audience: testCase.audience,
          signerKeyId: testCase.signer_key_id,
          ephemeralKeyMaterial: base64ToBytes(
            testCase.sender_ephemeral_key_material,
          ),
        },
      );

      expect(await sealed.open(testCase.answer)).toEqual(testCase.inner_answer);
    },
  );

  // The machine every test of the web's path stands in for a doorway with.
  it.each(cases)(
    "$name: the tests' own machine opens the case's envelope and seals the case's answer",
    async (testCase) => {
      const opened = await openRequestAsMachine(
        base64ToBytes(testCase.machine_private_key),
        testCase.envelope,
        testCase.audience,
        testCase.signer_key_id,
      );

      expect(opened.inner).toEqual(testCase.inner_request);
      expect(
        await opened.seal(
          testCase.inner_answer,
          base64ToBytes(testCase.response_nonce),
        ),
      ).toEqual(testCase.answer);
    },
  );
});

const AUDIENCE = "vm:host-0d0e5d8344bc4b019948c3c6266c573e";
const SIGNER_KEY_ID = "SHA256:nThbg6kXUpJWGl7E1IGOCspRomTxdCARLviKw6E5SY8";
const GRANT: InnerRequest = {
  method: "POST",
  path: "/doorway/v1/policy/grant",
  body: { scope: "slack-api", account: "", permissions: ["slack-read-all"] },
};

function machineKeys(): Promise<{
  privateKey: Uint8Array;
  publicKey: Uint8Array;
}> {
  return machineEncryptionKeys(new Uint8Array(32).fill(9));
}

/** A grant sealed to the tests' machine, and that request as the machine
 * opened it. */
async function sealedGrant() {
  const machine = await machineKeys();
  const sealed = await sealRequest(
    GRANT,
    { keyId: "5d1e07a93b2c4f10", publicKey: machine.publicKey },
    { audience: AUDIENCE, signerKeyId: SIGNER_KEY_ID },
  );
  const opened = await openRequestAsMachine(
    machine.privateKey,
    sealed.envelope,
    AUDIENCE,
    SIGNER_KEY_ID,
  );
  return { machine, sealed, opened };
}
describe("a sealed request", () => {
  it("opens at the machine as the inner request, and its answer opens here", async () => {
    const { sealed, opened } = await sealedGrant();
    const answer = await opened.seal({
      status: 200,
      body: { snapshot: { accounts: [] } },
    });

    expect(opened.inner).toEqual(GRANT);
    expect(await sealed.open(answer)).toEqual({
      status: 200,
      body: { snapshot: { accounts: [] } },
    });
  });

  it("is one kibibyte of ciphertext and its tag for a grant, a toggle and a read alike", async () => {
    const machine = await machineKeys();
    const key = { keyId: "5d1e07a93b2c4f10", publicKey: machine.publicKey };
    const options = { audience: AUDIENCE, signerKeyId: SIGNER_KEY_ID };

    const sizes = await Promise.all(
      [
        GRANT,
        { method: "GET" as const, path: "/doorway/v1/snapshot", body: null },
        {
          method: "POST" as const,
          path: "/doorway/v1/policy/toggle",
          body: {
            scope: "slack-api",
            account: "",
            permission: "slack-read-all",
            is_enabled: false,
          },
        },
      ].map(
        async (inner) =>
          base64ToBytes(
            (await sealRequest(inner, key, options)).envelope.ciphertext,
          ).length,
      ),
    );

    expect(sizes).toEqual([1040, 1040, 1040]);
  });

  it("names the audience and the signer in what it is sealed under", () => {
    const info = new TextDecoder().decode(requestInfo(AUDIENCE, SIGNER_KEY_ID));

    expect(info).toBe(
      `imbue-doorway signed path v1\0${AUDIENCE}\0${SIGNER_KEY_ID}`,
    );
  });

  it("does not open at the machine for another audience or another signer", async () => {
    const { machine, sealed } = await sealedGrant();

    await expect(
      openRequestAsMachine(
        machine.privateKey,
        sealed.envelope,
        "vm:host-another",
        SIGNER_KEY_ID,
      ),
    ).rejects.toThrow();
    await expect(
      openRequestAsMachine(
        machine.privateKey,
        sealed.envelope,
        AUDIENCE,
        "SHA256:another",
      ),
    ).rejects.toThrow();
  });

  it("does not open at the machine when what it holds is no inner request", async () => {
    const machine = await machineKeys();
    const sealedWith = (inner: unknown) =>
      sealRequest(
        inner as InnerRequest,
        { keyId: "5d1e07a93b2c4f10", publicKey: machine.publicKey },
        { audience: AUDIENCE, signerKeyId: SIGNER_KEY_ID },
      );
    const opening = async (inner: unknown) =>
      openRequestAsMachine(
        machine.privateKey,
        (await sealedWith(inner)).envelope,
        AUDIENCE,
        SIGNER_KEY_ID,
      );

    await expect(
      opening({ ...GRANT, body: ["slack-read-all"] }),
    ).rejects.toThrow();
    await expect(opening({ ...GRANT, method: "PUT" })).rejects.toThrow();
    await expect(
      opening({ method: "GET", path: GRANT.path }),
    ).rejects.toThrow();
  });

  it("does not open at the machine when it was padded by doubling above 64 KiB", async () => {
    const machine = await machineKeys();
    const suite = new CipherSuite({
      kem: new DhkemX25519HkdfSha256(),
      kdf: new HkdfSha256(),
      aead: new Aes256Gcm(),
    });
    const large: InnerRequest = {
      method: "POST",
      path: "/doorway/v1/browser-state/import",
      body: { key: "a-key", browser_state: "s".repeat(140_000) },
    };
    const sealAs = async (padded: Uint8Array) => {
      const sender = await suite.createSenderContext({
        recipientPublicKey: await suite.kem.deserializePublicKey(
          machine.publicKey,
        ),
        info: requestInfo(AUDIENCE, SIGNER_KEY_ID),
      });
      return {
        key_id: "5d1e07a93b2c4f10",
        enc: bytesToBase64(new Uint8Array(sender.enc)),
        ciphertext: bytesToBase64(new Uint8Array(await sender.seal(padded))),
      };
    };
    const opening = async (padded: Uint8Array) =>
      openRequestAsMachine(
        machine.privateKey,
        await sealAs(padded),
        AUDIENCE,
        SIGNER_KEY_ID,
      );
    const padded = pad(innerRequestBytes(large));
    const doubled = new Uint8Array(262_144);
    doubled.set(padded);

    expect(padded.length).toBe(196_608);
    expect((await opening(padded)).inner).toEqual(large);
    await expect(opening(doubled)).rejects.toThrow();
  });
});

describe("an answer", () => {
  it("opens only for the request it answers", async () => {
    const { sealed: first, opened } = await sealedGrant();
    const { sealed: second } = await sealedGrant();
    const answer = await opened.seal({ status: 200, body: {} });

    await expect(second.open(answer)).rejects.toThrow(UnreadableAnswerError);
    expect(await first.open(answer)).toEqual({ status: 200, body: {} });
  });

  it.each<{ name: string; change: (answer: AnswerEnvelope) => unknown }>([
    {
      name: "with another nonce",
      change: (answer) => ({
        ...answer,
        nonce: bytesToBase64(new Uint8Array(32)),
      }),
    },
    { name: "that is no object", change: () => null },
    { name: "that is a text", change: (answer) => JSON.stringify(answer) },
    {
      name: "with no nonce",
      change: (answer) => ({ ciphertext: answer.ciphertext }),
    },
    {
      name: "whose ciphertext is not base64",
      change: (answer) => ({ ...answer, ciphertext: "*" }),
    },
    {
      name: "whose ciphertext was changed",
      change: (answer) => {
        const bytes = base64ToBytes(answer.ciphertext);
        bytes[10] ^= 1;
        return { ...answer, ciphertext: bytesToBase64(bytes) };
      },
    },
  ])("is refused $name", async ({ change }) => {
    const { sealed, opened } = await sealedGrant();
    const answer = await opened.seal({ status: 200, body: {} });

    await expect(sealed.open(change(answer))).rejects.toThrow(
      UnreadableAnswerError,
    );
  });

  it("opens when a doorway of an earlier build padded it by doubling above 64 KiB, and in no other size", async () => {
    const { sealed, opened } = await sealedGrant();
    const inner = { status: 200, body: { browser_state: "s".repeat(140_000) } };
    const padded = pad(new TextEncoder().encode(JSON.stringify(inner)));
    const doubled = new Uint8Array(262_144);
    doubled.set(padded);
    const tooLarge = new Uint8Array(327_680);
    tooLarge.set(padded);

    expect(padded.length).toBe(196_608);
    expect(await sealed.open(await opened.sealPadded(padded))).toEqual(inner);
    expect(await sealed.open(await opened.sealPadded(doubled))).toEqual(inner);
    await expect(
      sealed.open(await opened.sealPadded(tooLarge)),
    ).rejects.toThrow(UnreadableAnswerError);
  });

  it("is refused when its plaintext is no inner answer", async () => {
    const { sealed, opened } = await sealedGrant();

    await expect(
      sealed.open(await opened.sealBytes(new TextEncoder().encode("[1, 2]"))),
    ).rejects.toThrow(UnreadableAnswerError);
    await expect(
      sealed.open(await opened.sealBytes(new TextEncoder().encode("not json"))),
    ).rejects.toThrow(UnreadableAnswerError);
  });
});
