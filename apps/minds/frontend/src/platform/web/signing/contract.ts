// What travels on the signed path, between this tab and the signed listener
// of a doorway: the two paths, the content types, the key answer, the
// envelopes, the padding, the labels of the encryption and the refusals.
// Written by hand. The doorway's own are `libs/doorway/src/signed/types.ts`,
// which `contract.test.ts` holds this file to, and the cases under
// `libs/doorway/tests/vectors/signing` hold the two implementations together.
//
// The design is specs/web-desktop-consolidation/phase_9_signed_path.md, and
// section 4.8 of phase_11_sign_in_on_the_web.md for a large body.

/** The two paths the signed listener serves. */
export const SIGNED_KEY_PATH = "/doorway/v1/signed/key";
export const SIGNED_ENVELOPE_PATH = "/doorway/v1/signed";

/** The content types of the bodies the signed listener sends and takes. */
export const KEY_CONTENT_TYPE = "application/vnd.imbue.doorway-key";
export const ENVELOPE_CONTENT_TYPE = "application/vnd.imbue.doorway-envelope";
export const REFUSAL_CONTENT_TYPE = "application/vnd.imbue.doorway-refusal";

/** The audience a request names for the workspace whose host is `hostId`. */
export function audienceOf(hostId: string): string {
  return `vm:${hostId}`;
}

/** The name of the HPKE suite, as the key answer states it. */
export const HPKE_SUITE_NAME =
  "DHKEM-X25519-HKDF-SHA256/HKDF-SHA256/AES-256-GCM";

/** The HPKE `info` of a request is these bytes, a zero byte, the audience, a
 * zero byte, and the key id of the request's signature (`SHA256:...`). */
export const HPKE_REQUEST_INFO_LABEL = "imbue-doorway signed path v1";

/** The exporter context the answer's secret is exported from the request's
 * HPKE context with, at 32 bytes. */
export const HPKE_RESPONSE_EXPORT_LABEL =
  "imbue-doorway signed path v1 response";

/** The answer's key and nonce are HKDF-SHA256 of that secret, with the salt
 * `enc` followed by the answer's `nonce`, expanded with these two infos to 32
 * and 12 bytes. The cipher is AES-256-GCM with no associated data. */
export const RESPONSE_KEY_INFO = "key";
export const RESPONSE_NONCE_INFO = "nonce";
export const RESPONSE_NONCE_BYTES = 32;

/** The padded form of some bytes is their length as four bytes, big-endian,
 * then the bytes, then zeros up to the smallest size that holds them:
 * `PADDING_FIRST_SIZE_BYTES` doubled as often as it takes, up to
 * `PADDING_STEP_BYTES`, and above that the next multiple of
 * `PADDING_STEP_BYTES`, where doubling would send up to twice what the bytes
 * hold. */
export const PADDING_LENGTH_PREFIX_BYTES = 4;
export const PADDING_FIRST_SIZE_BYTES = 1024;
export const PADDING_STEP_BYTES = 65_536;

/** The largest body the signed listener reads before it has checked the
 * request's signature: 256 KiB. */
export const SIGNED_BODY_LIMIT_BYTES = 262_144;

/** The largest body it reads at all: 8 MiB. A body above
 * `SIGNED_BODY_LIMIT_BYTES` is read only when the request states its length,
 * and only once the owner's signature over the request's headers has been
 * checked. */
export const SIGNED_LARGE_BODY_LIMIT_BYTES = 8_388_608;

/** The answer to `GET /doorway/v1/signed/key`. Signed, and not encrypted. */
export interface SignedKeyAnswer {
  /** The first 8 bytes of the SHA-256 of the public key, in hex. */
  readonly key_id: string;
  /** The 32 bytes of the doorway's X25519 public key, in base64. */
  readonly public_key: string;
  readonly suite: typeof HPKE_SUITE_NAME;
  /** The doorway's clock, in seconds since the epoch. */
  readonly now: number;
}

/** The body of `POST /doorway/v1/signed`. Each member but the first is base64. */
export interface RequestEnvelope {
  readonly key_id: string;
  /** The encapsulated key HPKE's sender made. */
  readonly enc: string;
  readonly ciphertext: string;
}

/** The body of its answer, with the status 200. Both members are base64. */
export interface AnswerEnvelope {
  readonly nonce: string;
  readonly ciphertext: string;
}

/** What a request's ciphertext holds, once it is opened and unpadded: one
 * owner operation. */
export interface InnerRequest {
  readonly method: "GET" | "POST";
  /** The operation's path on the owner side, such as `/doorway/v1/policy/grant`. */
  readonly path: string;
  /** The operation's body, and null for a read. */
  readonly body: Readonly<Record<string, unknown>> | null;
}

/** What an answer's ciphertext holds: what the owner socket would have answered. */
export interface InnerAnswer {
  readonly status: number;
  readonly body: unknown;
}

/** The paths an inner request may name. Any other is answered with an inner
 * 404 whose code is `NOT_FOUND`. The two over a browser state are carried to
 * a machine's doorway alone: the doorway of a user's computer serves neither. */
export const SIGNED_OPERATION_PATHS = [
  "/doorway/v1/status",
  "/doorway/v1/snapshot",
  "/doorway/v1/catalog",
  "/doorway/v1/credentials/add",
  "/doorway/v1/credentials/clear",
  "/doorway/v1/credentials/check",
  "/doorway/v1/services/register",
  "/doorway/v1/services/remove",
  "/doorway/v1/policy/grant",
  "/doorway/v1/policy/toggle",
  "/doorway/v1/policy/revoke",
  "/doorway/v1/policy/route",
  "/doorway/v1/requests",
  "/doorway/v1/requests/resolve",
  "/doorway/v1/browser-state/export",
  "/doorway/v1/browser-state/import",
] as const;

/** The codes of the refusals the listener gives outside the envelope. */
export const SIGNED_REFUSAL_CODES = [
  "SIGNATURE_REFUSED",
  "CLOCK_REFUSED",
  "WEB_ACCESS_CLOSED",
  "KEY_UNKNOWN",
  "BAD_ENVELOPE",
  "BODY_TOO_LARGE",
  "NOT_FOUND",
] as const;

export type SignedRefusalCode = (typeof SIGNED_REFUSAL_CODES)[number];

export const SIGNED_REFUSAL_STATUS: Readonly<
  Record<SignedRefusalCode, number>
> = {
  SIGNATURE_REFUSED: 401,
  CLOCK_REFUSED: 401,
  WEB_ACCESS_CLOSED: 403,
  KEY_UNKNOWN: 409,
  BAD_ENVELOPE: 400,
  BODY_TOO_LARGE: 413,
  NOT_FOUND: 404,
};

/** Which step of the profile's verifier refused a request, as the `detail`
 * of `SIGNATURE_REFUSED`. */
export const SIGNATURE_REFUSAL_DETAILS = [
  "WRONG_AUDIENCE",
  "UNKNOWN_KEY",
  "MALFORMED",
  "BAD_DIGEST",
  "BAD_SIGNATURE",
  "REPLAYED",
] as const;

export type SignatureRefusalDetail = (typeof SIGNATURE_REFUSAL_DETAILS)[number];

/** The body of a refusal outside the envelope. It is signed whenever the
 * request carried a `sig1` signature to bind it to, and this tab acts on one
 * only when it is signed. */
export interface SignedRefusal {
  /** A code this build does not know is kept as it came. */
  readonly code: SignedRefusalCode | string;
  readonly error: string;
  readonly detail: string | null;
  /** The doorway's clock, with `CLOCK_REFUSED`. */
  readonly now?: number;
  /** The key the doorway holds, with `KEY_UNKNOWN`. */
  readonly key?: SignedKeyAnswer;
}
