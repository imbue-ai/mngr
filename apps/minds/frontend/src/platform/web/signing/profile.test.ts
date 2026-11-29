// The signed envelope against the profile's own cases, which the Go server
// and the Python client are held to as well, and a request signed here.

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import * as ed from "@noble/ed25519";
import { describe, expect, it } from "vitest";
import { base64ToBytes } from "../account/secretbox";
import {
  generateKeypair,
  parseOpensshEd25519PublicKeyLine,
  sshFingerprint,
} from "../account/sshKey";
import {
  pinnedHostKeyFromLine,
  requestSignatureBase,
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
  verify_at: number;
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
  verify_at: number;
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

/** Rebuild what a signed request was signed over from its headers, and check
 * both that the description of it is the header's, byte for byte, and that
 * the signature is the key's over it. */
async function expectRequestSignatureVerifies(
  method: string,
  path: string,
  headers: Record<string, string>,
  publicKey: Uint8Array,
): Promise<void> {
  const input = headers["Signature-Input"];
  const { signatureInput, base } = requestSignatureBase(
    method,
    path,
    headers["Content-Digest"],
    headers["X-Exec-Audience"],
    headers["X-Exec-Public-Key"],
    Number(/;created=(\d+)/.exec(input)?.[1]),
    Number(/;expires=(\d+)/.exec(input)?.[1]),
    /;nonce="([^"]*)"/.exec(input)?.[1] ?? "",
    /;keyid="([^"]*)"/.exec(input)?.[1] ?? "",
  );
  expect(signatureInput).toBe(input);
  const signature = base64ToBytes(
    headers.Signature.trim().slice("sig1=:".length, -1),
  );
  expect(await ed.verifyAsync(signature, base, publicKey)).toBe(true);
}

describe("the profile's request cases", () => {
  // The cases that must be refused are refused by the server's policy
  // (authorized keys, audience, expiry). This side only signs, so what it
  // must agree on is what a signature is made over.
  const validRequests = vectors.requests.filter((v) => v.expect_valid);

  it.each(validRequests)(
    "$name is signed over what this implementation builds",
    async (vector) => {
      await expectRequestSignatureVerifies(
        vector.method,
        new URL(vector.url).pathname,
        vector.headers,
        parseOpensshEd25519PublicKeyLine(vector.headers["X-Exec-Public-Key"]),
      );
    },
  );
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
        await pinnedHostKeyFromLine(vector.host_key_line),
        vector.verify_at,
      );

      if (vector.expect_valid)
        await expect(verification).resolves.toBeUndefined();
      else await expect(verification).rejects.toThrow();
    },
  );

  it("names a host key by the fingerprint the cases give it", async () => {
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
      await pinnedHostKeyFromLine(vector.host_key_line),
      vector.verify_at,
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
    await expectRequestSignatureVerifies(
      "POST",
      "/run",
      { ...headers },
      keypair.publicKey,
    );
  });
});
