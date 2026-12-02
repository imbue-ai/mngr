// The signature profile against its own cases, which the doorway's verifier
// is held to as well, and a request signed here.

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { base64ToBytes } from "../account/secretbox";
import {
  generateKeypair,
  parseOpensshEd25519PublicKeyLine,
  sshFingerprint,
} from "../account/sshKey";
import { keyOf, verdictOfSignedRequest } from "../machine/fakeMachine.testing";
import type { SignatureVerdict } from "../machine/fakeMachine.testing";
import {
  pinnedAnswerKeyFromLine,
  signRequest,
  verifyResponse,
  verifyStreamTrailer,
} from "./profile";

/** One signed request of the profile's cases, and whether a verifier takes it. */
interface RequestCase {
  name: string;
  expect_valid: boolean;
  method: string;
  url: string;
  audience: string;
  authorized_key_line: string;
  body_b64: string;
  verify_at: number;
  headers: Record<string, string>;
}

/** One signed answer of the profile's cases. */
interface ResponseCase {
  name: string;
  expect_valid: boolean;
  status_code: number;
  host_key_line: string;
  host_key_id: string;
  request_headers: Record<string, string>;
  request_method: string;
  request_url: string;
  body_b64: string;
  headers: Record<string, string>;
}

/** One stream's closing signature of the profile's cases. */
interface StreamCase {
  name: string;
  expect_valid: boolean;
  host_key_line: string;
  host_key_id: string;
  stream_bytes_b64: string;
  request_signature: string;
  created: number;
  signature: string;
}

/** The profile's own cases, which the doorway's verifier is held to as well. */
const vectors = JSON.parse(
  readFileSync(
    fileURLToPath(
      new URL(
        "../../../../../../../libs/doorway/tests/vectors/signing/owner_exec_vectors.json",
        import.meta.url,
      ),
    ),
    "utf-8",
  ),
) as { requests: RequestCase[]; responses: ResponseCase[]; streams: StreamCase[] };

const textEncoder = new TextEncoder();

function headersFrom(map: Record<string, string>): Headers {
  const headers = new Headers();
  for (const [key, value] of Object.entries(map)) headers.set(key, value);
  return headers;
}

/** What the stand-in machine's verifier, which the tests of the web's sender
 * run against, makes of one of the profile's request cases. */
function verdictOfCase(vector: RequestCase): Promise<SignatureVerdict> {
  return verdictOfSignedRequest(
    vector.method,
    new URL(vector.url).pathname,
    headersFrom(vector.headers),
    base64ToBytes(vector.body_b64),
    {
      audience: vector.audience,
      authorizedKeys: new Set([keyOf(vector.authorized_key_line)]),
      now: vector.verify_at,
      usedNonces: new Set(),
    },
  );
}

describe("the profile's request cases", () => {
  it.each(vectors.requests)(
    "$name is accepted by the stand-in machine's verifier: $expect_valid",
    async (vector) => {
      expect((await verdictOfCase(vector)).kind === "ACCEPTED").toBe(
        vector.expect_valid,
      );
    },
  );

  it("refuses each case that is not valid for what the doorway's verifier says is wrong with it", async () => {
    const refused = vectors.requests.filter((vector) => !vector.expect_valid);

    const verdictByName = Object.fromEntries(
      await Promise.all(
        refused.map(async (vector) => [vector.name, await verdictOfCase(vector)]),
      ),
    ) as Record<string, SignatureVerdict>;

    expect(verdictByName).toEqual({
      "run-unauthorized-key": { kind: "SIGNATURE_REFUSED", detail: "UNKNOWN_KEY" },
      "run-wrong-audience": { kind: "SIGNATURE_REFUSED", detail: "WRONG_AUDIENCE" },
      "run-tampered-body": { kind: "SIGNATURE_REFUSED", detail: "BAD_DIGEST" },
      "run-expired": { kind: "CLOCK_REFUSED" },
    });
  });
});

describe("the profile's response cases", () => {
  it.each(vectors.responses)(
    "$name verifies: $expect_valid",
    async (vector) => {
      const verification = verifyResponse(
        vector.status_code,
        headersFrom(vector.headers),
        base64ToBytes(vector.body_b64),
        {
          method: vector.request_method,
          path: new URL(vector.request_url).pathname,
          signatureHeader: vector.request_headers.Signature,
        },
        await pinnedAnswerKeyFromLine(vector.host_key_line),
      );

      if (vector.expect_valid)
        await expect(verification).resolves.toBeUndefined();
      else await expect(verification).rejects.toThrow();
    },
  );

  it("names an answer key by the fingerprint the cases give it", async () => {
    const [vector] = vectors.responses;

    expect(
      await sshFingerprint(
        parseOpensshEd25519PublicKeyLine(vector.host_key_line),
      ),
    ).toBe(vector.host_key_id);
  });
});

describe("the profile's stream cases", () => {
  it.each(vectors.streams)("$name verifies: $expect_valid", async (vector) => {
    const verification = verifyStreamTrailer(
      base64ToBytes(vector.stream_bytes_b64),
      vector.request_signature,
      {
        type: "signature",
        created: vector.created,
        keyid: vector.host_key_id,
        tag: "imbue-owner-exec-stream",
        signature: vector.signature,
      },
      await pinnedAnswerKeyFromLine(vector.host_key_line),
    );

    if (vector.expect_valid)
      await expect(verification).resolves.toBeUndefined();
    else await expect(verification).rejects.toThrow();
  });
});

describe("a request signed here", () => {
  it("carries the profile's headers, with a signature over what they describe", async () => {
    const keypair = await generateKeypair();
    const body = textEncoder.encode(JSON.stringify({ command: ["true"] }));

    const { headers } = await signRequest(
      keypair,
      "POST",
      "/run",
      body,
      "vm:host-xyz",
      1755300000,
      "nonce-a-sufficiently-long-value",
    );

    expect(headers["Signature-Input"]).toContain('tag="imbue-owner-exec"');
    expect(headers["Signature-Input"]).toContain(
      '("@method" "@path" "content-digest" "x-exec-audience" "x-exec-public-key")',
    );
    expect(headers["Signature-Input"]).toContain(
      ";created=1755300000;expires=1755300060;",
    );
    expect(headers["X-Exec-Audience"]).toBe("vm:host-xyz");
    expect(headers["Content-Digest"]).toMatch(/^sha-256=:.+:$/);
    expect(
      await verdictOfSignedRequest("POST", "/run", new Headers({ ...headers }), body, {
        audience: "vm:host-xyz",
        authorizedKeys: new Set([keyOf(headers["X-Exec-Public-Key"])]),
        now: 1755300000,
        usedNonces: new Set(),
      }),
    ).toEqual({ kind: "ACCEPTED", signedAt: 1755300000 });
  });
});
