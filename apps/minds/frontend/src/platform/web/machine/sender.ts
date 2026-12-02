// How an owner's operation reaches a workspace's machine from a browser tab:
// the signed path of specs/web-desktop-consolidation/phase_9_signed_path.md.
//
// A request crosses the workspace's container, which an agent controls, so
// the operation is sealed to the machine's encryption key, the envelope is
// signed with the workspace's key, and the answer is accepted only when the
// key the workspace's record names signed it for that request. What comes
// back is the operation's own status and answer, as the desktop's sender
// hands back what a pass-through carried.
//
// A failure of the path itself is a refusal with a code of this sender's own,
// so that every sentence a page shows for one is worded from a code
// (`src/machine/wording.ts`).

import { STATUS_PATH } from "../../machine/doorway";
import { operationPath } from "../../machine/operations";
import type { OperationName } from "../../machine/operations";
import { DOORWAY_OWNER_PREFIX } from "../../machine/sender";
import type { OperationSender } from "../../machine/sender";
import { TextResponseBody, isJsonObject } from "../../result";
import type { Fetcher, RequestResult } from "../../result";
import { base64ToBytes } from "../account/secretbox";
import { createSigningClient } from "../signing/client";
import type { UnverifiedExchange, VerifiedAnswer } from "../signing/client";
import {
  ENVELOPE_CONTENT_TYPE,
  HPKE_SUITE_NAME,
  SIGNED_ENVELOPE_PATH,
  SIGNED_KEY_PATH,
} from "../signing/contract";
import type { InnerRequest, SignedKeyAnswer } from "../signing/contract";
import { sealRequest, UnreadableAnswerError } from "../signing/envelope";
import type { MachineEncryptionKey } from "../signing/envelope";
import { NoMachineOriginError } from "../workspace/reach";
import type { WorkspaceKeys, WorkspaceKeysReader } from "./keys";

/** The codes this sender refuses with, for a failure of the path itself. */
export const WEB_SENDER_CODES = [
  "NO_MACHINE_ORIGIN",
  "NO_SIGNING_KEY",
  "NO_ANSWER_KEY",
  "MACHINE_NOT_REACHED",
  "MACHINE_ANSWER_UNVERIFIED",
  "OPERATION_NOT_SERVED",
] as const;

export type WebSenderCode = (typeof WEB_SENDER_CODES)[number];

// A plain sentence for a log and for "See details", as an operation's own
// refusal carries one. No page shows it as its message.
const ERROR_BY_CODE: Readonly<Record<WebSenderCode, string>> = {
  NO_MACHINE_ORIGIN:
    "The workspace's share gateway names no address for its machine.",
  NO_SIGNING_KEY: "The tab holds no key to sign a request to the machine with.",
  NO_ANSWER_KEY:
    "The workspace's record names no key the machine's answers are signed with.",
  MACHINE_NOT_REACHED: "The machine gave no signed answer.",
  MACHINE_ANSWER_UNVERIFIED:
    "An answer came that the key the workspace's record names did not sign.",
  OPERATION_NOT_SERVED: "The machine's doorway does not serve the operation.",
};

const STATUS_BY_CODE: Readonly<Record<WebSenderCode, number>> = {
  NO_MACHINE_ORIGIN: 502,
  NO_SIGNING_KEY: 502,
  NO_ANSWER_KEY: 502,
  MACHINE_NOT_REACHED: 502,
  MACHINE_ANSWER_UNVERIFIED: 502,
  OPERATION_NOT_SERVED: 501,
};

const HTTP_OK = 200;
const KEY_UNKNOWN_CODE = "KEY_UNKNOWN";
const CLOCK_REFUSED_CODE = "CLOCK_REFUSED";
const PATH_NOT_SERVED_CODE = "NOT_FOUND";
const ENCRYPTION_KEY_BYTES = 32;

const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder();

/** A refusal of this sender's own. */
export function webSenderRefusal(
  code: WebSenderCode,
  detail: string | null = null,
): Extract<RequestResult, { ok: false }> {
  return {
    ok: false,
    status: STATUS_BY_CODE[code],
    body: { code, error: ERROR_BY_CODE[code], detail },
    answeredBy: "upstream",
  };
}

/** A sender that refuses every operation as one the machine does not serve:
 * what stands where another platform has a second path. */
export const NOT_SERVED_SENDER: OperationSender = {
  read: () => Promise.resolve(webSenderRefusal("OPERATION_NOT_SERVED")),
  send: () => Promise.resolve(webSenderRefusal("OPERATION_NOT_SERVED")),
};

export interface WebMachineSenderDeps {
  /** Reaches the machine origin of a workspace's share gateway. */
  readonly machineFetcher: (workspaceId: string) => Fetcher;
  /** Finds the machine origin of a workspace's share gateway, and throws as
   * the fetcher does for a workspace that has none or is not reached. */
  readonly findMachineOrigin: (workspaceId: string) => Promise<string>;
  readonly keys: WorkspaceKeysReader;
  /** The tab's clock, in milliseconds. */
  readonly now?: () => number;
}

/** The signed path as a sender, and as what reads a doorway's status through
 * the same envelope. */
export interface WebMachineSender extends OperationSender {
  status(workspaceId: string): Promise<RequestResult>;
}

/** What the tab keeps about one workspace's machine for as long as it lives. */
interface MachineSession {
  /** The machine's encryption key, or null before it was read. */
  encryptionKey: MachineEncryptionKey | null;
  /** The answer key that signed for the encryption key: the tab trusts the
   * one only by the other. "" while no encryption key is held. */
  encryptionKeyVouchedBy: string;
  /** The machine's clock less the tab's, in seconds. */
  clockOffsetSeconds: number;
}

/** How one try at an exchange ended. */
type Attempt =
  | { readonly kind: "ANSWERED"; readonly result: RequestResult }
  /** The machine holds another encryption key, which is now kept. */
  | { readonly kind: "KEY_REPLACED"; readonly refusal: RequestResult }
  /** The machine's clock differs, and the difference is now kept. */
  | { readonly kind: "CLOCK_LEARNED"; readonly refusal: RequestResult }
  /** An answer came that the answer key did not sign for this request. */
  | { readonly kind: "UNVERIFIED"; readonly detail: string };

function jsonOf(bytes: Uint8Array): unknown {
  try {
    return JSON.parse(textDecoder.decode(bytes)) as unknown;
  } catch {
    return null;
  }
}

/** A verified answer this build cannot read, with what was wrong with it. */
function unreadableAnswer(detail: string): RequestResult {
  return {
    ok: false,
    status: 502,
    body: { error: "The machine's answer could not be read.", detail },
    answeredBy: "upstream",
  };
}

/** What a throw on the way to the machine origin comes to: the workspace has
 * none, or it was not reached. */
function originRefusal(error: unknown): RequestResult {
  return webSenderRefusal(
    error instanceof NoMachineOriginError
      ? "NO_MACHINE_ORIGIN"
      : "MACHINE_NOT_REACHED",
    error instanceof Error ? error.message : String(error),
  );
}

/** A key answer as an encryption key, or null for one this build cannot use. */
function encryptionKeyOf(
  answer: unknown,
): { key: MachineEncryptionKey; now: number } | null {
  if (!isJsonObject(answer)) return null;
  const { key_id, public_key, suite, now } = answer as Partial<SignedKeyAnswer>;
  if (
    typeof key_id !== "string" ||
    typeof public_key !== "string" ||
    suite !== HPKE_SUITE_NAME ||
    typeof now !== "number"
  )
    return null;
  let publicKey: Uint8Array;
  try {
    publicKey = base64ToBytes(public_key);
  } catch {
    return null;
  }
  if (publicKey.length !== ENCRYPTION_KEY_BYTES) return null;
  return { key: { keyId: key_id, publicKey }, now };
}

export function createWebMachineSender(
  deps: WebMachineSenderDeps,
): WebMachineSender {
  const now = deps.now ?? Date.now;
  const sessions = new Map<string, MachineSession>();

  function sessionOf(workspaceId: string): MachineSession {
    let session = sessions.get(workspaceId);
    if (session === undefined) {
      session = {
        encryptionKey: null,
        encryptionKeyVouchedBy: "",
        clockOffsetSeconds: 0,
      };
      sessions.set(workspaceId, session);
    }
    return session;
  }

  const tabSeconds = (): number => Math.floor(now() / 1000);

  function learnClock(session: MachineSession, machineSeconds: number): void {
    session.clockOffsetSeconds = machineSeconds - tabSeconds();
  }

  /** How an exchange that brought no verified answer reads. */
  function unverified(exchange: UnverifiedExchange): Attempt {
    if (exchange.kind === "UNVERIFIED")
      return { kind: "UNVERIFIED", detail: exchange.detail };
    if (exchange.kind === "UNSIGNED")
      return {
        kind: "ANSWERED",
        result: webSenderRefusal(
          "MACHINE_NOT_REACHED",
          `an answer with no signature came (HTTP ${exchange.status})`,
        ),
      };
    return { kind: "ANSWERED", result: originRefusal(exchange.error) };
  }

  /** What a signed refusal outside the envelope comes to. The tab acts on
   * the two it can mend, reads the one for a path the listener does not serve
   * as a machine that was not reached, and hands every other back as the
   * machine gave it. `answerKeyLine` names the key the refusal was verified
   * by. */
  function refused(
    session: MachineSession,
    answer: VerifiedAnswer,
    answerKeyLine: string,
  ): Attempt {
    const parsed = jsonOf(answer.body);
    const body = isJsonObject(parsed) ? parsed : null;
    const refusal: RequestResult = {
      ok: false,
      status: answer.status,
      body,
      answeredBy: "upstream",
    };
    const code = body?.["code"];
    if (code === KEY_UNKNOWN_CODE) {
      const replaced = encryptionKeyOf(body?.["key"]);
      if (replaced === null) return { kind: "ANSWERED", result: refusal };
      session.encryptionKey = replaced.key;
      session.encryptionKeyVouchedBy = answerKeyLine;
      learnClock(session, replaced.now);
      return { kind: "KEY_REPLACED", refusal };
    }
    if (code === CLOCK_REFUSED_CODE) {
      const machineSeconds = body?.["now"];
      if (typeof machineSeconds !== "number")
        return { kind: "ANSWERED", result: refusal };
      learnClock(session, machineSeconds);
      return { kind: "CLOCK_LEARNED", refusal };
    }
    // A request's signature covers its path and not its query, and the
    // listener serves neither of its paths under one, so whoever carries a
    // request can have this refusal signed for it. Inside the envelope the
    // same code is an operation's own answer, which this must not pass for.
    if (code === PATH_NOT_SERVED_CODE)
      return {
        kind: "ANSWERED",
        result: webSenderRefusal(
          "MACHINE_NOT_REACHED",
          "the machine's signed listener answered for a path this tab did not ask for",
        ),
      };
    return { kind: "ANSWERED", result: refusal };
  }

  async function attempt(
    workspaceId: string,
    keys: WorkspaceKeys,
    inner: InnerRequest,
  ): Promise<Attempt> {
    const session = sessionOf(workspaceId);
    const client = createSigningClient({
      fetcher: deps.machineFetcher(workspaceId),
      audience: keys.audience,
      keypair: keys.signingKey,
      answerKey: keys.answerKey,
      nowUnix: () => tabSeconds() + session.clockOffsetSeconds,
    });

    // An encryption key is the machine's only on the word of the answer key
    // that signed for it, so one the record no longer names vouches for none.
    if (session.encryptionKeyVouchedBy !== keys.answerKeyLine)
      session.encryptionKey = null;
    if (session.encryptionKey === null) {
      const read = await client.request(
        "GET",
        SIGNED_KEY_PATH,
        new Uint8Array(0),
      );
      if (read.kind !== "VERIFIED") return unverified(read);
      if (read.status !== HTTP_OK)
        return refused(session, read, keys.answerKeyLine);
      // What a verified answer is follows from its status and the request it
      // is bound to. Its content type is not signed, so whoever carries the
      // answer could change it, and it decides nothing here.
      const answered = encryptionKeyOf(jsonOf(read.body));
      if (answered === null)
        return {
          kind: "ANSWERED",
          result: unreadableAnswer(
            "the machine's encryption key is not one this build can seal a request to",
          ),
        };
      session.encryptionKey = answered.key;
      session.encryptionKeyVouchedBy = keys.answerKeyLine;
      learnClock(session, answered.now);
    }

    const sealed = await sealRequest(inner, session.encryptionKey, {
      audience: keys.audience,
      signerKeyId: keys.signerKeyId,
    });
    const sent = await client.request(
      "POST",
      SIGNED_ENVELOPE_PATH,
      textEncoder.encode(JSON.stringify(sealed.envelope)),
      { contentType: ENVELOPE_CONTENT_TYPE },
    );
    if (sent.kind !== "VERIFIED") return unverified(sent);
    if (sent.status !== HTTP_OK)
      return refused(session, sent, keys.answerKeyLine);
    try {
      const answer = await sealed.open(jsonOf(sent.body));
      const isOk = answer.status >= 200 && answer.status < 300;
      if (isOk)
        return {
          kind: "ANSWERED",
          result: { ok: true, status: answer.status, body: answer.body },
        };
      const body = answer.body;
      return {
        kind: "ANSWERED",
        result: {
          ok: false,
          status: answer.status,
          body:
            body === null || isJsonObject(body)
              ? body
              : new TextResponseBody(JSON.stringify(body)),
          answeredBy: "upstream",
        },
      };
    } catch (error) {
      if (!(error instanceof UnreadableAnswerError)) throw error;
      return { kind: "ANSWERED", result: unreadableAnswer(error.message) };
    }
  }

  async function carry(
    workspaceId: string,
    inner: InnerRequest,
  ): Promise<RequestResult> {
    // Found before the record is read: a workspace with no machine origin is
    // told so whatever its record holds, since no key of the record mends it.
    try {
      await deps.findMachineOrigin(workspaceId);
    } catch (error) {
      return originRefusal(error);
    }
    const loaded = await deps.keys.load(workspaceId);
    if (!loaded.ok) return webSenderRefusal(loaded.code, loaded.detail);
    let keys = loaded.keys;
    // Each mend is tried once: a machine that refuses again after it is
    // answered as it refused.
    let isKeyReplaced = false;
    let isClockLearned = false;
    let isRecordReadAgain = false;
    for (;;) {
      const tried = await attempt(workspaceId, keys, inner);
      if (tried.kind === "ANSWERED") return tried.result;
      if (tried.kind === "KEY_REPLACED") {
        if (isKeyReplaced) return tried.refusal;
        isKeyReplaced = true;
        continue;
      }
      if (tried.kind === "CLOCK_LEARNED") {
        if (isClockLearned) return tried.refusal;
        isClockLearned = true;
        continue;
      }
      // The doorway's answer key may have been made again since the record
      // was last read: a desktop that syncs writes the new one there.
      if (isRecordReadAgain)
        return webSenderRefusal("MACHINE_ANSWER_UNVERIFIED", tried.detail);
      isRecordReadAgain = true;
      const fresh = await deps.keys.load(workspaceId, { isFresh: true });
      if (!fresh.ok || fresh.keys.answerKeyLine === keys.answerKeyLine)
        return webSenderRefusal("MACHINE_ANSWER_UNVERIFIED", tried.detail);
      keys = fresh.keys;
    }
  }

  const pathOf = (operation: OperationName): string =>
    `${DOORWAY_OWNER_PREFIX}/${operationPath(operation)}`;

  async function carried(
    workspaceId: string,
    inner: InnerRequest,
  ): Promise<RequestResult> {
    try {
      return await carry(workspaceId, inner);
    } catch (error) {
      // A defect, or a browser that lacks what the path needs: a client
      // method never rejects.
      console.error("A signed request to a machine stopped on an error", error);
      return webSenderRefusal(
        "MACHINE_NOT_REACHED",
        error instanceof Error ? error.message : String(error),
      );
    }
  }

  return {
    status: (workspaceId) =>
      carried(workspaceId, { method: "GET", path: STATUS_PATH, body: null }),
    read: (workspaceId, operation) =>
      carried(workspaceId, {
        method: "GET",
        path: pathOf(operation),
        body: null,
      }),
    // A request is sealed and signed before it is sent, which a closing page
    // may not finish, so no send of this path outlives its page.
    send: (workspaceId, operation, body) =>
      carried(workspaceId, {
        method: "POST",
        path: pathOf(operation),
        body: body as Readonly<Record<string, unknown>>,
      }),
  };
}
