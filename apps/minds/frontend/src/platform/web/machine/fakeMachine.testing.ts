// A stand-in for the machine origin of a workspace's share gateway, for the
// tests of the web's machine client: the signed listener of a doorway, as
// section 4 of specs/web-desktop-consolidation/phase_9_signed_path.md has it.
// It verifies a request's signature by the profile's steps, opens the
// envelope with its own key, carries the inner operation out against the
// state a test gives it, and answers a sealed answer signed with its answer
// key.
//
// It holds a request to the listener's sizes of section 4.8 of
// specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md as a doorway
// does, though not to an operation's own limit, and keeps a browser state as
// section 4.6 has a machine keep one, for a test that names the two
// operations over it among `operations`.
//
// Deliberately NOT named *.test.ts so vitest does not collect it.

import * as ed from "@noble/ed25519";
import {
  machineCatalog,
  machineSnapshot,
  machineUpdate,
} from "../../machine/fixtures.testing";
import type {
  MachineCatalog,
  MachineRequest,
  MachineSnapshot,
  MachineUpdate,
  RecordedVerdict,
} from "../../machine/operations";
import { OPERATION_NAMES } from "../../machine/operations";
import type { JsonObject } from "../../result";
import { bytesToBase64, base64ToBytes } from "../account/secretbox";
import {
  keypairFromSeed,
  opensshPrivateKeyPem,
  opensshPublicKeyLine,
  parseOpensshEd25519PublicKeyLine,
  sshFingerprint,
} from "../account/sshKey";
import type { Ed25519Keypair } from "../account/sshKey";
import {
  ENVELOPE_CONTENT_TYPE,
  HPKE_SUITE_NAME,
  KEY_CONTENT_TYPE,
  REFUSAL_CONTENT_TYPE,
  SIGNED_BODY_LIMIT_BYTES,
  SIGNED_ENVELOPE_PATH,
  SIGNED_KEY_PATH,
  SIGNED_LARGE_BODY_LIMIT_BYTES,
  SIGNED_OPERATION_PATHS,
  SIGNED_REFUSAL_STATUS,
} from "../signing/contract";
import type {
  AnswerEnvelope,
  InnerAnswer,
  InnerRequest,
  RequestEnvelope,
  SignedKeyAnswer,
  SignedRefusalCode,
} from "../signing/contract";
import {
  encryptionKeyIdOf,
  machineEncryptionKeys,
  openRequestAsMachine,
} from "../signing/machineEnvelope.testing";
import {
  contentDigest,
  CREATED_WINDOW_SECONDS,
  requestSignatureBase,
  requestSignatureMember,
  responseSignatureBase,
} from "../signing/profile";
import type { WorkspaceRequest } from "../workspace/fakeGateway.testing";

const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder();

/** A workspace's SSH key that can sign, for a test's record. */
export interface TestWorkspaceKey {
  readonly keypair: Ed25519Keypair;
  readonly publicKeyLine: string;
  readonly privateKeyPem: string;
}

/** The workspace key every byte of whose seed is `fill`. */
export async function testWorkspaceKey(fill = 3): Promise<TestWorkspaceKey> {
  const keypair = await keypairFromSeed(new Uint8Array(32).fill(fill));
  return {
    keypair,
    publicKeyLine: opensshPublicKeyLine(keypair.publicKey, "minds-web"),
    privateKeyPem: opensshPrivateKeyPem(
      keypair,
      "minds-web",
      new Uint8Array(4).fill(1),
    ),
  };
}

/** One request the machine opened, as it read it. */
export interface CarriedOperation {
  readonly method: string;
  readonly path: string;
  readonly body: unknown;
  /** The `created` the request was signed with. */
  readonly signedAt: number;
}

interface EncryptionKeys {
  readonly privateKey: Uint8Array;
  readonly publicKey: Uint8Array;
  readonly keyId: string;
}

function refusalBody(
  code: SignedRefusalCode,
  detail: string | null,
  extra: JsonObject = {},
): JsonObject {
  return {
    code,
    error: `the listener refused the request: ${code}`,
    detail,
    ...extra,
  };
}

/** The first two space-separated parts of a public key line: its type and key. */
export function keyOf(publicKeyLine: string): string {
  return publicKeyLine.trim().split(/\s+/).slice(0, 2).join(" ");
}

/** What a listener holds a request's signature to. */
export interface SignatureVerifier {
  readonly audience: string;
  /** The keys that may sign, each as `keyOf` gives it. */
  readonly authorizedKeys: ReadonlySet<string>;
  /** The listener's clock, in seconds. */
  readonly now: number;
  /** The nonces of the requests accepted so far, which an accepted request joins. */
  readonly usedNonces: Set<string>;
}

/** What the profile's verifier makes of a request. */
export type SignatureVerdict =
  | { readonly kind: "ACCEPTED"; readonly signedAt: number }
  /** No signature to bind a refusal to. */
  | { readonly kind: "UNSIGNED" }
  | { readonly kind: "CLOCK_REFUSED" }
  | { readonly kind: "SIGNATURE_REFUSED"; readonly detail: string };

/** The profile's verifier steps, in order: the verdict of the first step a
 * request fails, or its acceptance. The profile's own cases hold it
 * (`signing/profile.test.ts`). */
export async function verdictOfSignedRequest(
  method: string,
  path: string,
  headers: Headers,
  body: Uint8Array,
  verifier: SignatureVerifier,
): Promise<SignatureVerdict> {
  const signatureHeader = headers.get("Signature") ?? "";
  const input = headers.get("Signature-Input") ?? "";
  if (!/^sig1=:.+:$/.test(signatureHeader)) return { kind: "UNSIGNED" };
  const refused = (detail: string): SignatureVerdict => ({
    kind: "SIGNATURE_REFUSED",
    detail,
  });
  const audience = headers.get("X-Exec-Audience") ?? "";
  if (audience !== verifier.audience) return refused("WRONG_AUDIENCE");
  const publicKeyLine = headers.get("X-Exec-Public-Key") ?? "";
  if (!verifier.authorizedKeys.has(keyOf(publicKeyLine)))
    return refused("UNKNOWN_KEY");
  const publicKey = parseOpensshEd25519PublicKeyLine(publicKeyLine);
  const created = Number(/;created=(\d+)/.exec(input)?.[1]);
  const expires = Number(/;expires=(\d+)/.exec(input)?.[1]);
  const nonce = /;nonce="([^"]*)"/.exec(input)?.[1] ?? "";
  const keyId = /;keyid="([^"]*)"/.exec(input)?.[1] ?? "";
  const digestHeader = headers.get("Content-Digest") ?? "";
  const { signatureInput, base } = requestSignatureBase(
    method,
    path,
    digestHeader,
    audience,
    publicKeyLine,
    created,
    expires,
    nonce,
    keyId,
  );
  if (
    signatureInput !== input ||
    nonce.length < 16 ||
    keyId !== (await sshFingerprint(publicKey))
  )
    return refused("MALFORMED");
  if (
    Math.abs(verifier.now - created) > CREATED_WINDOW_SECONDS ||
    verifier.now >= expires
  )
    return { kind: "CLOCK_REFUSED" };
  const isDigestTheBodys = digestHeader === (await contentDigest(body));
  // A doorway reads a body above this size only once every step that
  // needs none has passed, so such a body is held to its digest last.
  const isBodyReadFirst = body.length <= SIGNED_BODY_LIMIT_BYTES;
  if (isBodyReadFirst && !isDigestTheBodys) return refused("BAD_DIGEST");
  const signature = base64ToBytes(signatureHeader.slice("sig1=:".length, -1));
  if (!(await ed.verifyAsync(signature, base, publicKey)))
    return refused("BAD_SIGNATURE");
  if (verifier.usedNonces.has(nonce)) return refused("REPLAYED");
  verifier.usedNonces.add(nonce);
  if (!isDigestTheBodys) return refused("BAD_DIGEST");
  return { kind: "ACCEPTED", signedAt: created };
}

export class FakeMachine {
  /** The host whose audience the listener accepts. */
  hostId: string;
  /** The machine's clock less the test's, in seconds. */
  clockOffsetSeconds = 0;
  /** Whether nothing is bound behind the machine origin: the gateway then
   * answers for itself. */
  isClosed = false;
  /** Whether the listener fails inside, which it answers with a bare status
   * and nothing signed. */
  isFailing = false;
  /** A key answers are signed with in place of the answer key, as something
   * that is not the machine would sign. */
  impostorKey: Ed25519Keypair | null = null;
  /** A refusal every envelope is answered with, signed, in place of being
   * opened. `isStated` has it carry what a doorway's own carries: its time
   * with `CLOCK_REFUSED`, and its key with `KEY_UNKNOWN`. */
  refusing: {
    code: SignedRefusalCode;
    detail: string | null;
    isStated?: boolean;
  } | null = null;
  /** Whether a refusal is sent with no signature. */
  isRefusalUnsigned = false;
  /** What the key answer holds in place of the machine's own members, as a
   * doorway of another kind would answer. */
  keyAnswerOverride: Partial<SignedKeyAnswer> = {};
  /** The content type a 200 is sent under in place of the listener's own. */
  answerContentType: string | null = null;
  /** What a sealed answer is changed into before it is signed and sent. */
  changeSealedAnswer: (sealed: AnswerEnvelope) => unknown = (sealed) => sealed;
  /** The operations the doorway's status names. */
  operations: string[] = [...OPERATION_NAMES];
  snapshot: MachineSnapshot = machineSnapshot();
  catalog: MachineCatalog = machineCatalog();
  pending: MachineRequest[] = [];
  resolved: RecordedVerdict[] = [];
  /** Whether the machine's owner chose to keep a browser on it. */
  browserStateChoice: "UNSET" | "KEEP" | "DISCARD" = "UNSET";
  /** The browser state the machine holds, as the base64 it took one in, or
   * null for none. It is handed out as it came: a test that takes one back
   * and has it handed out again does both under one key. */
  browserState: string | null = null;
  /** What the machine holds of the update of its own software, which a test moves. */
  update: MachineUpdate = machineUpdate();
  /** What an operation answers in place of the machine's own answer; null
   * leaves it to the machine. */
  onOperation: (
    inner: InnerRequest,
  ) => InnerAnswer | null | Promise<InnerAnswer | null> = () => null;
  /** Hold every operation at `path` unanswered, until the function this
   * answers is called. It takes the place of `onOperation`. */
  holdOperation(path: string): () => void {
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    this.onOperation = async (inner) => {
      if (inner.path === path) await held;
      return null;
    };
    return () => release();
  }

  /** Every operation carried out, oldest first. */
  readonly carried: CarriedOperation[] = [];
  /** Every request received on either path, as "METHOD path". */
  readonly received: string[] = [];

  private answerKey: Ed25519Keypair;
  private encryption: EncryptionKeys;
  private encryptionSeed = 20;
  private readonly authorized = new Set<string>();
  private readonly usedNonces = new Set<string>();
  private readonly nowMs: () => number;

  private constructor(
    hostId: string,
    answerKey: Ed25519Keypair,
    encryption: EncryptionKeys,
    nowMs: () => number,
  ) {
    this.hostId = hostId;
    this.answerKey = answerKey;
    this.encryption = encryption;
    this.nowMs = nowMs;
  }

  static async create(
    hostId: string,
    nowMs: () => number = Date.now,
  ): Promise<FakeMachine> {
    return new FakeMachine(
      hostId,
      await keypairFromSeed(new Uint8Array(32).fill(5)),
      await FakeMachine.encryptionKeysOf(20),
      nowMs,
    );
  }

  private static async encryptionKeysOf(fill: number): Promise<EncryptionKeys> {
    const keys = await machineEncryptionKeys(new Uint8Array(32).fill(fill));
    return { ...keys, keyId: await encryptionKeyIdOf(keys.publicKey) };
  }

  /** The public half of the key answers are signed with, as a record names it. */
  get answerKeyLine(): string {
    return opensshPublicKeyLine(this.answerKey.publicKey, "");
  }

  /** The machine's time, in seconds. */
  now(): number {
    return Math.floor(this.nowMs() / 1000) + this.clockOffsetSeconds;
  }

  /** Let the holder of a key sign, as a line of root's authorized_keys does. */
  authorize(publicKeyLine: string): void {
    this.authorized.add(keyOf(publicKeyLine));
  }

  /** Make the answer key again, as a doorway that lost its key's file does. */
  async remakeAnswerKey(): Promise<void> {
    this.answerKey = await keypairFromSeed(new Uint8Array(32).fill(6));
  }

  /** Make a new encryption key, as a doorway that restarts does. */
  async restart(): Promise<void> {
    this.encryptionSeed += 1;
    this.encryption = await FakeMachine.encryptionKeysOf(this.encryptionSeed);
    this.usedNonces.clear();
  }

  /** The operations carried out, as "METHOD path". */
  lines(): string[] {
    return this.carried.map((each) => `${each.method} ${each.path}`);
  }

  private keyAnswer(): SignedKeyAnswer {
    return {
      key_id: this.encryption.keyId,
      public_key: bytesToBase64(this.encryption.publicKey),
      suite: HPKE_SUITE_NAME,
      now: this.now(),
    };
  }

  private async signed(
    status: number,
    contentType: string,
    body: unknown,
    request: { method: string; path: string; signatureHeader: string },
    isSigned = true,
  ): Promise<Response> {
    const bytes = textEncoder.encode(JSON.stringify(body));
    if (!isSigned)
      return new Response(bytes, {
        status,
        headers: { "Content-Type": contentType },
      });
    const signer = this.impostorKey ?? this.answerKey;
    const digest = await contentDigest(bytes);
    const { signatureInput, base } = responseSignatureBase(
      status,
      digest,
      request.method,
      request.path,
      requestSignatureMember(request.signatureHeader),
      this.now(),
      await sshFingerprint(signer.publicKey),
    );
    return new Response(bytes, {
      status,
      headers: {
        "Content-Type": contentType,
        "Content-Digest": digest,
        "Signature-Input": signatureInput,
        Signature: `sig1=:${bytesToBase64(await ed.signAsync(base, signer.seed))}:`,
      },
    });
  }

  /** What a doorway's own refusal carries beside its code. */
  private stateFor(code: SignedRefusalCode): JsonObject {
    if (code === "CLOCK_REFUSED") return { now: this.now() };
    if (code === "KEY_UNKNOWN")
      return { key: this.keyAnswer() as unknown as JsonObject };
    return {};
  }

  private refusal(
    code: SignedRefusalCode,
    detail: string | null,
    request: { method: string; path: string; signatureHeader: string },
    extra: JsonObject = {},
  ): Promise<Response> {
    return this.signed(
      SIGNED_REFUSAL_STATUS[code],
      REFUSAL_CONTENT_TYPE,
      refusalBody(code, detail, extra),
      request,
      !this.isRefusalUnsigned,
    );
  }

  /** What the listener makes of a request's signature: the refusal it
   * answers, or when an accepted request was signed. */
  private async refusalOfSignature(
    method: string,
    path: string,
    headers: Headers,
    body: Uint8Array,
  ): Promise<{ response: Response } | { signedAt: number }> {
    const request = {
      method,
      path,
      signatureHeader: headers.get("Signature") ?? "",
    };
    const now = this.now();
    const verdict = await verdictOfSignedRequest(method, path, headers, body, {
      audience: `vm:${this.hostId}`,
      authorizedKeys: this.authorized,
      now,
      usedNonces: this.usedNonces,
    });
    switch (verdict.kind) {
      case "ACCEPTED":
        return { signedAt: verdict.signedAt };
      case "UNSIGNED":
        return {
          response: new Response(
            JSON.stringify(refusalBody("SIGNATURE_REFUSED", "MALFORMED")),
            { status: 401, headers: { "Content-Type": REFUSAL_CONTENT_TYPE } },
          ),
        };
      case "CLOCK_REFUSED":
        return {
          response: await this.refusal("CLOCK_REFUSED", null, request, {
            now,
          }),
        };
      case "SIGNATURE_REFUSED":
        return {
          response: await this.refusal(
            "SIGNATURE_REFUSED",
            verdict.detail,
            request,
          ),
        };
    }
  }

  /** What the owner's operations answer, as the state stands. */
  private async carryOut(inner: InnerRequest): Promise<InnerAnswer> {
    const own = await this.onOperation(inner);
    if (own !== null) return own;
    const operationPath = inner.path.replace("/doorway/v1/", "");
    const notFound: InnerAnswer = {
      status: 404,
      body: { code: "NOT_FOUND", error: "No such operation.", detail: null },
    };
    if (!(SIGNED_OPERATION_PATHS as readonly string[]).includes(inner.path))
      return notFound;
    if (operationPath === "status")
      return {
        status: 200,
        body: {
          doorway_version: "0.9.0",
          package_version: this.update.installed_version,
          latchkey_version: "2.19.1",
          generation: 2,
          role: "machine",
          operations: this.operations,
          catalog_version: this.catalog.version,
          agent_listener: { state: "SERVING", reason: null },
          signed_listener: {
            state: "OPEN",
            reason: null,
            host_id: this.hostId,
            answer_key: this.answerKeyLine,
          },
          credential_store: "MACHINE",
          plugins: [],
        },
      };
    if (!this.operations.includes(operationPath.replace("/", ".")))
      return notFound;
    switch (operationPath) {
      case "snapshot":
        return { status: 200, body: this.snapshot };
      case "catalog":
        return { status: 200, body: this.catalog };
      case "requests":
        return {
          status: 200,
          body: { pending: this.pending, resolved: this.resolved },
        };
      case "requests/resolve":
      case "requests/grant-limited": {
        const body = inner.body ?? {};
        const requestId = body["request_id"];
        const request = this.pending.find(
          (each) => each.request_id === requestId,
        );
        if (request === undefined) {
          const given = this.resolved.find(
            (each) => each.request_id === requestId,
          );
          return given === undefined
            ? {
                status: 404,
                body: {
                  code: "UNKNOWN_REQUEST",
                  error: "No such request.",
                  detail: null,
                },
              }
            : {
                status: 409,
                body: {
                  code: "REQUEST_RESOLVED",
                  error: "The request has a verdict.",
                  detail: null,
                  verdict: given.verdict,
                },
              };
        }
        this.pending = this.pending.filter((each) => each !== request);
        this.resolved.push({
          request_id: request.request_id,
          agent_id: request.agent_id,
          kind: request.kind,
          // Granting for a number of requests names no verdict: it is `GRANTED`.
          verdict: String(body["verdict"] ?? "GRANTED"),
          resolved_at: new Date(this.now() * 1000).toISOString(),
        });
        return { status: 200, body: { snapshot: this.snapshot } };
      }
      case "update":
        return { status: 200, body: this.update };
      case "credentials/check":
        return { status: 200, body: { accounts: [] } };
      case "services/register":
        return {
          status: 200,
          body: { snapshot: this.snapshot, service: "custom" },
        };
      case "browser-state/export":
        return {
          status: 200,
          body: {
            choice: this.browserStateChoice,
            browser_state:
              this.browserStateChoice === "KEEP" ? this.browserState : null,
            is_trimmed: false,
          },
        };
      case "browser-state/import": {
        const sent = (inner.body ?? {})["browser_state"];
        this.browserState = typeof sent === "string" ? sent : null;
        this.browserStateChoice =
          this.browserState === null ? "DISCARD" : "KEEP";
        return {
          status: 200,
          body: { snapshot: this.snapshot, choice: this.browserStateChoice },
        };
      }
      default:
        return { status: 200, body: { snapshot: this.snapshot } };
    }
  }

  /** What the machine origin answers one request the gateway let through. */
  readonly answer = async (request: WorkspaceRequest): Promise<Response> => {
    const { pathname, search } = new URL(request.url);
    const method = request.method.toUpperCase();
    this.received.push(`${method} ${pathname}`);
    // Nothing is bound: the gateway's proxy answers its own page.
    if (this.isClosed)
      return new Response("<html>bad gateway</html>", {
        status: 502,
        headers: { "Content-Type": "text/html" },
      });
    if (this.isFailing) return new Response(null, { status: 503 });
    const headers = new Headers(request.init.headers);
    const isServed =
      search === "" &&
      ((pathname === SIGNED_KEY_PATH && method === "GET") ||
        (pathname === SIGNED_ENVELOPE_PATH && method === "POST"));
    // Any other path, method or query is no route of the listener. The
    // refusal is signed when the request carried a signature to bind it to.
    if (!isServed) {
      const signatureHeader = headers.get("Signature") ?? "";
      return this.signed(
        404,
        REFUSAL_CONTENT_TYPE,
        refusalBody("NOT_FOUND", null),
        { method, path: pathname, signatureHeader },
        /^sig1=:.+:$/.test(signatureHeader),
      );
    }
    const sent = request.init.body;
    const body =
      sent === undefined || sent === null
        ? new Uint8Array(0)
        : (sent as Uint8Array);
    // A doorway reads no body above this size, whoever signed the request.
    if (body.length > SIGNED_LARGE_BODY_LIMIT_BYTES) {
      const signatureHeader = headers.get("Signature") ?? "";
      return this.signed(
        SIGNED_REFUSAL_STATUS.BODY_TOO_LARGE,
        REFUSAL_CONTENT_TYPE,
        refusalBody("BODY_TOO_LARGE", null),
        { method, path: pathname, signatureHeader },
        /^sig1=:.+:$/.test(signatureHeader),
      );
    }
    const checked = await this.refusalOfSignature(
      method,
      pathname,
      headers,
      body,
    );
    if ("response" in checked) return checked.response;
    const signedRequest = {
      method,
      path: pathname,
      signatureHeader: headers.get("Signature") ?? "",
    };
    if (pathname === SIGNED_KEY_PATH)
      return this.signed(
        200,
        this.answerContentType ?? KEY_CONTENT_TYPE,
        { ...this.keyAnswer(), ...this.keyAnswerOverride },
        signedRequest,
      );
    if (this.refusing !== null)
      return this.refusal(
        this.refusing.code,
        this.refusing.detail,
        signedRequest,
        this.refusing.isStated === true ? this.stateFor(this.refusing.code) : {},
      );
    const envelope = JSON.parse(textDecoder.decode(body)) as RequestEnvelope;
    if (envelope.key_id !== this.encryption.keyId)
      return this.refusal("KEY_UNKNOWN", null, signedRequest, {
        key: this.keyAnswer() as unknown as JsonObject,
      });
    let opened;
    try {
      opened = await openRequestAsMachine(
        this.encryption.privateKey,
        envelope,
        headers.get("X-Exec-Audience") ?? "",
        /;keyid="([^"]*)"/.exec(headers.get("Signature-Input") ?? "")?.[1] ??
          "",
      );
    } catch {
      return this.refusal("BAD_ENVELOPE", null, signedRequest);
    }
    this.carried.push({
      method: opened.inner.method,
      path: opened.inner.path,
      body: opened.inner.body,
      signedAt: checked.signedAt,
    });
    return this.signed(
      200,
      this.answerContentType ?? ENVELOPE_CONTENT_TYPE,
      this.changeSealedAnswer(
        await opened.seal(await this.carryOut(opened.inner)),
      ),
      signedRequest,
    );
  };
}
