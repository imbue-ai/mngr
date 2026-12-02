// The signing client against a machine of the test's own, which signs its
// answers with its answer key as the profile says, or fails to in one way.

import * as ed from "@noble/ed25519";
import { describe, expect, it } from "vitest";
import { bytesToBase64 } from "../account/secretbox";
import { keypairFromSeed, sshFingerprint } from "../account/sshKey";
import type { Ed25519Keypair } from "../account/sshKey";
import type { Fetcher } from "../../result";
import { createSigningClient } from "./client";
import type { SigningClient } from "./client";
import {
  contentDigest,
  requestSignatureMember,
  responseSignatureBase,
  streamTrailerBase,
} from "./profile";
import type { PinnedAnswerKey } from "./profile";

const NOW = 1786928267;
const AUDIENCE = "vm:host-abcd";
const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder();

interface Received {
  path: string;
  method: string;
  headers: Record<string, string>;
  body: string | null;
}

/** What the machine does differently from the profile, to be refused. */
interface Misbehaviour {
  signingKey?: Ed25519Keypair;
  isBodyChangedAfterSigning?: boolean;
  isSignedForAnotherRequest?: boolean;
  isUnsigned?: boolean;
  isUnanswered?: boolean;
  createdAt?: number;
  isTrailerLeftOut?: boolean;
  isLineDroppedAfterSigning?: boolean;
  status?: number;
}

interface Machine {
  fetcher: Fetcher;
  received: Received[];
  answerKey: PinnedAnswerKey;
}

async function answerKeypair(): Promise<Ed25519Keypair> {
  return keypairFromSeed(new Uint8Array(32).fill(5));
}

/** A machine that answers `answer` to every request, signed with its answer
 * key, and a stream of `lines` to a request for `/stream`. */
async function machine(
  answer: unknown,
  lines: unknown[],
  misbehaviour: Misbehaviour = {},
): Promise<Machine> {
  const answerKeys = await answerKeypair();
  const answerKey = {
    publicKey: answerKeys.publicKey,
    keyId: await sshFingerprint(answerKeys.publicKey),
  };
  const signingSeed = (misbehaviour.signingKey ?? answerKeys).seed;
  const created = misbehaviour.createdAt ?? NOW;
  const received: Received[] = [];

  const fetcher: Fetcher = async (path, init) => {
    const method = init?.method ?? "GET";
    const headers = init?.headers as Record<string, string>;
    received.push({
      path,
      method,
      headers,
      body:
        init?.body === undefined || init.body === null
          ? null
          : textDecoder.decode(init.body as Uint8Array),
    });
    const requestSignature = misbehaviour.isSignedForAnotherRequest
      ? `sig1=:${bytesToBase64(new Uint8Array(64).fill(1))}:`
      : headers["Signature"];

    if (path === "/stream") {
      const text = lines.map((line) => `${JSON.stringify(line)}\n`).join("");
      const base = await streamTrailerBase(
        textEncoder.encode(text),
        requestSignatureMember(requestSignature).slice(1, -1),
        answerKey.keyId,
        created,
      );
      const trailer = {
        type: "signature",
        created,
        keyid: answerKey.keyId,
        tag: "imbue-owner-exec-stream",
        signature: bytesToBase64(await ed.signAsync(base, signingSeed)),
      };
      const sentLines = misbehaviour.isLineDroppedAfterSigning
        ? text.split("\n").slice(1).join("\n")
        : text;
      return new Response(
        sentLines +
          (misbehaviour.isTrailerLeftOut ? "" : `${JSON.stringify(trailer)}\n`),
        { status: misbehaviour.status ?? 200 },
      );
    }

    const status = misbehaviour.status ?? 200;
    const body = textEncoder.encode(JSON.stringify(answer));
    if (misbehaviour.isUnsigned) return new Response(body, { status });
    if (misbehaviour.isUnanswered) throw new TypeError("Failed to fetch");
    const digest = await contentDigest(body);
    const { signatureInput, base } = responseSignatureBase(
      status,
      digest,
      method,
      path,
      requestSignatureMember(requestSignature),
      created,
      answerKey.keyId,
    );
    const signature = bytesToBase64(await ed.signAsync(base, signingSeed));
    return new Response(
      misbehaviour.isBodyChangedAfterSigning
        ? textEncoder.encode(JSON.stringify({ changed: true }))
        : body,
      {
        status,
        headers: {
          "Content-Digest": digest,
          "Signature-Input": signatureInput,
          Signature: `sig1=:${signature}:`,
        },
      },
    );
  };
  return { fetcher, received, answerKey };
}

async function clientOf(target: Machine): Promise<SigningClient> {
  return createSigningClient({
    fetcher: target.fetcher,
    audience: AUDIENCE,
    keypair: await keypairFromSeed(new Uint8Array(32).fill(3)),
    answerKey: target.answerKey,
    nowUnix: () => NOW,
  });
}

function jsonOf(body: Uint8Array): unknown {
  return JSON.parse(textDecoder.decode(body));
}

const REQUEST_BODY = textEncoder.encode(JSON.stringify({ path: "a.txt" }));
const LINES = [
  { type: "stdout", data: "hello\n" },
  { type: "exit", code: 0 },
];

describe("a signed request", () => {
  it("is sent with the profile's headers, bound to the audience and the time", async () => {
    const target = await machine({ exists: true }, []);

    await (await clientOf(target)).request("POST", "/read-file", REQUEST_BODY);

    const [request] = target.received;
    expect(request.path).toBe("/read-file");
    expect(request.method).toBe("POST");
    expect(request.body).toBe('{"path":"a.txt"}');
    expect(request.headers["X-Exec-Audience"]).toBe(AUDIENCE);
    expect(request.headers["Content-Digest"]).toBe(
      await contentDigest(REQUEST_BODY),
    );
    expect(request.headers["Signature-Input"]).toContain(
      `;created=${NOW};expires=${NOW + 60};`,
    );
    expect(request.headers["Signature"]).toMatch(/^sig1=:.+:$/);
  });

  it("is sent under the content type its caller gives, and under none otherwise", async () => {
    const target = await machine({}, []);
    const client = await clientOf(target);

    await client.request("POST", "/read-file", REQUEST_BODY, {
      contentType: "application/vnd.imbue.doorway-envelope",
    });
    await client.request("POST", "/read-file", REQUEST_BODY);

    expect(target.received[0].headers["Content-Type"]).toBe(
      "application/vnd.imbue.doorway-envelope",
    );
    expect("Content-Type" in target.received[1].headers).toBe(false);
  });

  it("uses a new nonce for every request", async () => {
    const target = await machine({}, []);
    const client = await clientOf(target);

    await client.request("POST", "/read-file", REQUEST_BODY);
    await client.request("POST", "/read-file", REQUEST_BODY);

    const nonces = target.received.map(
      (request) =>
        /;nonce="([^"]*)"/.exec(request.headers["Signature-Input"])?.[1],
    );
    expect(nonces[0]).toBeTruthy();
    expect(nonces[0]).not.toBe(nonces[1]);
  });

  it("sends no body and names no content type with a GET", async () => {
    const target = await machine({}, []);

    await (
      await clientOf(target)
    ).request("GET", "/grants", new Uint8Array(0), {
      contentType: "application/json",
    });

    expect(target.received[0].body).toBeNull();
    expect("Content-Type" in target.received[0].headers).toBe(false);
  });
});

describe("an answer to a signed request", () => {
  it("is handed back when the pinned key signed it for this request", async () => {
    const target = await machine({ exists: true }, []);

    const answer = await (
      await clientOf(target)
    ).request("POST", "/read-file", REQUEST_BODY);

    expect(answer.kind).toBe("VERIFIED");
    if (answer.kind !== "VERIFIED") return;
    expect(answer.status).toBe(200);
    expect(jsonOf(answer.body)).toEqual({ exists: true });
  });

  it("is handed back with its status when it is a signed refusal", async () => {
    const target = await machine({ error: "no such file" }, [], {
      status: 404,
    });

    const answer = await (
      await clientOf(target)
    ).request("POST", "/read-file", REQUEST_BODY);

    expect(answer.kind).toBe("VERIFIED");
    if (answer.kind !== "VERIFIED") return;
    expect(answer.status).toBe(404);
    expect(jsonOf(answer.body)).toEqual({ error: "no such file" });
  });

  it("is not held to this tab's clock: one signed long before the tab's time is taken", async () => {
    const target = await machine({ exists: true }, [], {
      createdAt: NOW - 86_400,
    });

    const answer = await (
      await clientOf(target)
    ).request("POST", "/read-file", REQUEST_BODY);

    expect(answer.kind).toBe("VERIFIED");
  });

  it.each<{ name: string; misbehaviour: () => Promise<Misbehaviour> }>([
    {
      name: "signed by another key",
      misbehaviour: async () => ({
        signingKey: await keypairFromSeed(new Uint8Array(32).fill(8)),
      }),
    },
    {
      name: "changed after it was signed",
      misbehaviour: async () => ({ isBodyChangedAfterSigning: true }),
    },
    {
      name: "signed for another request",
      misbehaviour: async () => ({ isSignedForAnotherRequest: true }),
    },
  ])("is answered as unverified when it is $name", async ({ misbehaviour }) => {
    const target = await machine({ exists: true }, [], await misbehaviour());

    const answer = await (
      await clientOf(target)
    ).request("POST", "/read-file", REQUEST_BODY);

    expect(answer.kind).toBe("UNVERIFIED");
  });

  it("is answered as unsigned when it carries no signature at all", async () => {
    const target = await machine({ exists: true }, [], {
      isUnsigned: true,
      status: 502,
    });

    const answer = await (
      await clientOf(target)
    ).request("POST", "/read-file", REQUEST_BODY);

    expect(answer).toEqual({ kind: "UNSIGNED", status: 502 });
  });

  it("is answered as none when nothing answers", async () => {
    const target = await machine({ exists: true }, [], { isUnanswered: true });

    const answer = await (
      await clientOf(target)
    ).request("POST", "/read-file", REQUEST_BODY);

    expect(answer.kind).toBe("NO_ANSWER");
  });
});

describe("a streamed answer to a signed request", () => {
  it("is handed back line by line once the pinned key's signature over the lines holds", async () => {
    const target = await machine({}, LINES);
    const seen: unknown[] = [];

    const stream = await (
      await clientOf(target)
    ).stream("POST", "/stream", REQUEST_BODY, {
      onEvent: (event) => seen.push(event),
    });

    expect(stream.kind).toBe("VERIFIED");
    if (stream.kind !== "VERIFIED") return;
    expect(stream.events).toEqual(LINES);
    expect(seen).toEqual(LINES);
  });

  it.each<{
    name: string;
    kind: string;
    misbehaviour: () => Promise<Misbehaviour>;
  }>([
    {
      name: "it ends without a signature",
      kind: "UNSIGNED",
      misbehaviour: async () => ({ isTrailerLeftOut: true }),
    },
    {
      name: "a line is missing from what was signed",
      kind: "UNVERIFIED",
      misbehaviour: async () => ({ isLineDroppedAfterSigning: true }),
    },
    {
      name: "another key signed it",
      kind: "UNVERIFIED",
      misbehaviour: async () => ({
        signingKey: await keypairFromSeed(new Uint8Array(32).fill(8)),
      }),
    },
    {
      name: "it was signed for another request",
      kind: "UNVERIFIED",
      misbehaviour: async () => ({ isSignedForAnotherRequest: true }),
    },
    {
      name: "the request was refused",
      kind: "UNSIGNED",
      misbehaviour: async () => ({ status: 403 }),
    },
  ])("is not handed back when $name", async ({ kind, misbehaviour }) => {
    const target = await machine({}, LINES, await misbehaviour());

    const stream = await (
      await clientOf(target)
    ).stream("POST", "/stream", REQUEST_BODY);

    expect(stream.kind).toBe(kind);
  });
});
