// A client that signs each request with a workspace's SSH key and accepts an
// answer only when the pinned answer key signed it for that request
// (profile.ts has the profile). The web's machine sender is built over it
// (`web/machine/sender.ts`).
//
// It answers a result for every way an exchange ends, since what a caller
// does next depends on which, and throws only for a request it could not
// sign. An answer is not held to this tab's clock, since one that answers a
// request just signed is new by that binding.

import { bytesToBase64, randomBytes } from "../account/secretbox";
import type { Ed25519Keypair } from "../account/sshKey";
import type { Fetcher, JsonObject } from "../../result";
import { signRequest, verifyResponse, verifyStreamTrailer } from "./profile";
import type { PinnedAnswerKey, StreamTrailer } from "./profile";

const NONCE_LENGTH_BYTES = 18;
const TRAILER_TYPE = "signature";
const SIGNATURE_HEADERS = ["Content-Digest", "Signature", "Signature-Input"];

const textEncoder = new TextEncoder();

export interface SigningClientOptions {
  /** Reaches the server that checks the signature. The path it is handed is
   * the one that is signed. */
  fetcher: Fetcher;
  /** What the signature is bound to, so that it is good for one server only:
   * `vm:<host id>`. */
  audience: string;
  /** The workspace's SSH key, which the server holds the public half of. */
  keypair: Ed25519Keypair;
  /** The key the server signs its answers with. Every answer is checked
   * against it. */
  answerKey: PinnedAnswerKey;
  /** The time a request is signed with, in seconds; the clock's when left
   * out. A caller that knows the server's clock differs hands the server's. */
  nowUnix?: () => number;
}

/** How an exchange that brought no verified answer ended.
 *
 * - `NO_ANSWER`: nothing answered. `error` is what the fetcher threw.
 * - `UNSIGNED`: an answer came that carries no signature at all, as an
 *   answer of something in front of the server does.
 * - `UNVERIFIED`: an answer came with a signature that is not the pinned
 *   key's over this request and this body. */
export type UnverifiedExchange =
  | { readonly kind: "NO_ANSWER"; readonly error: unknown }
  | { readonly kind: "UNSIGNED"; readonly status: number }
  | {
      readonly kind: "UNVERIFIED";
      readonly status: number;
      readonly detail: string;
    };

/** An answer the pinned key signed for the request that asked for it. */
export interface VerifiedAnswer {
  readonly kind: "VERIFIED";
  readonly status: number;
  readonly body: Uint8Array;
}

/** A streamed answer whose every line the pinned key signed. */
export interface VerifiedStream {
  readonly kind: "VERIFIED";
  readonly status: number;
  /** The stream's lines, each a JSON object, without the closing signature. */
  readonly events: JsonObject[];
}

export interface SignedRequestOptions {
  /** The `Content-Type` the body is sent under. A request with no body
   * names none. */
  readonly contentType?: string;
}

export interface SigningClient {
  /** Send one signed request, and answer its verified answer whatever its
   * status, or how the exchange ended without one. */
  request(
    method: string,
    path: string,
    body: Uint8Array,
    options?: SignedRequestOptions,
  ): Promise<VerifiedAnswer | UnverifiedExchange>;
  /** Send one signed request whose answer is a stream of JSON lines closed by
   * a signature over them. `onEvent` sees each line as it arrives, before the
   * stream is known to be whole. A stream that was refused, or that ends
   * without a signature of the pinned key over exactly the lines received,
   * is answered as unsigned or unverified. */
  stream(
    method: string,
    path: string,
    body: Uint8Array,
    options?: SignedRequestOptions & {
      readonly onEvent?: (event: JsonObject) => void;
    },
  ): Promise<VerifiedStream | UnverifiedExchange>;
}

interface SignedExchange {
  response: Response;
  signatureHeader: string;
  signatureB64: string;
}

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

export function createSigningClient(
  options: SigningClientOptions,
): SigningClient {
  const nowUnix = options.nowUnix ?? (() => Math.floor(Date.now() / 1000));

  async function signedFetch(
    method: string,
    path: string,
    body: Uint8Array,
    contentType: string | undefined,
  ): Promise<
    SignedExchange | Extract<UnverifiedExchange, { kind: "NO_ANSWER" }>
  > {
    const nonce = bytesToBase64(randomBytes(NONCE_LENGTH_BYTES));
    const { headers, signatureB64 } = await signRequest(
      options.keypair,
      method,
      path,
      body,
      options.audience,
      nowUnix(),
      nonce,
    );
    const isBodySent = method !== "GET";
    try {
      const response = await options.fetcher(path, {
        method,
        headers: {
          ...headers,
          ...(isBodySent && contentType !== undefined
            ? { "Content-Type": contentType }
            : {}),
        },
        body: isBodySent ? (body as BodyInit) : undefined,
      });
      return { response, signatureHeader: headers.Signature, signatureB64 };
    } catch (error) {
      return { kind: "NO_ANSWER", error };
    }
  }

  return {
    async request(method, path, body, requestOptions) {
      const exchange = await signedFetch(
        method,
        path,
        body,
        requestOptions?.contentType,
      );
      if ("kind" in exchange) return exchange;
      const { response } = exchange;
      let answered: Uint8Array;
      try {
        answered = new Uint8Array(await response.arrayBuffer());
      } catch (error) {
        return { kind: "NO_ANSWER", error };
      }
      const isSigned = SIGNATURE_HEADERS.some(
        (name) => response.headers.get(name) !== null,
      );
      if (!isSigned) return { kind: "UNSIGNED", status: response.status };
      try {
        await verifyResponse(
          response.status,
          response.headers,
          answered,
          { method, path, signatureHeader: exchange.signatureHeader },
          options.answerKey,
        );
      } catch (error) {
        return {
          kind: "UNVERIFIED",
          status: response.status,
          detail: messageOf(error),
        };
      }
      return {
        kind: "VERIFIED",
        status: response.status,
        body: answered,
      };
    },

    async stream(method, path, body, streamOptions) {
      const exchange = await signedFetch(
        method,
        path,
        body,
        streamOptions?.contentType,
      );
      if ("kind" in exchange) return exchange;
      const response = exchange.response;
      if (!response.ok || response.body === null)
        return { kind: "UNSIGNED", status: response.status };
      const events: JsonObject[] = [];
      // The closing signature is over the bytes of every line before it, each
      // with its newline, as the server sent them.
      let signedText = "";
      let trailer: StreamTrailer | null = null;
      const consume = (line: string): void => {
        if (!line.trim()) return;
        const event = JSON.parse(line) as JsonObject;
        if (event["type"] === TRAILER_TYPE) {
          trailer = event as unknown as StreamTrailer;
          return;
        }
        signedText += `${line}\n`;
        events.push(event);
        streamOptions?.onEvent?.(event);
      };
      try {
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffered = "";
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          buffered += decoder.decode(value, { stream: true });
          const lines = buffered.split("\n");
          buffered = lines.pop() ?? "";
          for (const line of lines) consume(line);
        }
        if (buffered) consume(buffered);
      } catch (error) {
        return {
          kind: "UNVERIFIED",
          status: response.status,
          detail: messageOf(error),
        };
      }
      if (trailer === null)
        return { kind: "UNSIGNED", status: response.status };
      try {
        await verifyStreamTrailer(
          textEncoder.encode(signedText),
          exchange.signatureB64,
          trailer,
          options.answerKey,
        );
      } catch (error) {
        return {
          kind: "UNVERIFIED",
          status: response.status,
          detail: messageOf(error),
        };
      }
      return { kind: "VERIFIED", status: response.status, events };
    },
  };
}
