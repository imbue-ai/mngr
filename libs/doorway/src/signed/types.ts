import type { AgentListenerStatus } from '../status.js';

/**
 * What travels on the signed path, between a web client's tab and a doorway's
 * signed listener. The tab's sender holds the same shapes
 * (apps/minds/frontend/src/platform/web/machine/), and the cases of
 * tests/vectors/signing/ hold the two together.
 *
 * The path is specified in
 * specs/web-desktop-consolidation/phase_9_signed_path.md. A request is signed
 * as docs/signature_profile.md says and encrypted as this file says.
 */

/** The two paths the signed listener serves. Every other path is a 404. */
export const SIGNED_KEY_PATH = '/doorway/v1/signed/key';
export const SIGNED_ENVELOPE_PATH = '/doorway/v1/signed';

/** The port a machine's signed listener binds, and the port a workspace served by the user's computer reaches it on. */
export const SIGNED_LISTENER_PORT = 1990;

/**
 * The content types of the bodies the signed listener sends and takes. None
 * of them is one the share gateway's proxy compresses, so a body's digest is
 * over the bytes a browser receives.
 */
export const KEY_CONTENT_TYPE = 'application/vnd.imbue.doorway-key';
export const ENVELOPE_CONTENT_TYPE = 'application/vnd.imbue.doorway-envelope';
export const REFUSAL_CONTENT_TYPE = 'application/vnd.imbue.doorway-refusal';

/** The audience a request names for the workspace whose host is `hostId`. */
export function audienceOf(hostId: string): string {
  return `vm:${hostId}`;
}

/** The name of the HPKE suite, as the key answer states it. */
export const HPKE_SUITE_NAME = 'DHKEM-X25519-HKDF-SHA256/HKDF-SHA256/AES-256-GCM';

/**
 * The HPKE `info` of a request is these bytes, a zero byte, the audience, a
 * zero byte, and the key id of the request's signature (`SHA256:...`).
 */
export const HPKE_REQUEST_INFO_LABEL = 'imbue-doorway signed path v1';

/** The exporter context the answer's secret is exported from the request's HPKE context with, at 32 bytes. */
export const HPKE_RESPONSE_EXPORT_LABEL = 'imbue-doorway signed path v1 response';

/**
 * The answer's key and nonce are HKDF-SHA256 of that secret, with the salt
 * `enc` followed by the answer's `nonce`, expanded with these two infos to 32
 * and 12 bytes. The cipher is AES-256-GCM with no associated data.
 */
export const RESPONSE_KEY_INFO = 'key';
export const RESPONSE_NONCE_INFO = 'nonce';
export const RESPONSE_NONCE_BYTES = 32;

/**
 * The padded form of some bytes is their length as four bytes, big-endian,
 * then the bytes, then zeros up to the smallest size that holds them:
 * `PADDING_FIRST_SIZE_BYTES` doubled as often as it takes, up to
 * `PADDING_STEP_BYTES`, and above that the next multiple of
 * `PADDING_STEP_BYTES`, where doubling would send up to twice what the bytes
 * hold.
 */
export const PADDING_LENGTH_PREFIX_BYTES = 4;
export const PADDING_FIRST_SIZE_BYTES = 1024;
export const PADDING_STEP_BYTES = 65_536;

/**
 * The largest body the signed listener reads before it has checked the
 * request's signature: 256 KiB, which is what anyone who reaches the
 * listener can make it hold.
 */
export const SIGNED_BODY_LIMIT_BYTES = 262_144;

/**
 * The largest body it reads at all: 8 MiB. A body above
 * `SIGNED_BODY_LIMIT_BYTES` is read only when the request states its length,
 * and only once the owner's signature over the request's headers has been
 * checked.
 */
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

/** What a request's ciphertext holds, once it is opened and unpadded: one owner operation. */
export interface InnerRequest {
  readonly method: 'GET' | 'POST';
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

/**
 * The paths an inner request may name. Any other is answered with an inner
 * 404 whose code is `NOT_FOUND`: the five documents, the device operations,
 * the machine group and the stream of request changes are never carried.
 * The two over a browser state are carried to a machine's doorway alone,
 * since the doorway of the user's computer serves neither.
 */
export const SIGNED_OPERATION_PATHS = [
  '/doorway/v1/status',
  '/doorway/v1/snapshot',
  '/doorway/v1/catalog',
  '/doorway/v1/credentials/add',
  '/doorway/v1/credentials/clear',
  '/doorway/v1/credentials/check',
  '/doorway/v1/services/register',
  '/doorway/v1/services/remove',
  '/doorway/v1/policy/grant',
  '/doorway/v1/policy/toggle',
  '/doorway/v1/policy/revoke',
  '/doorway/v1/policy/route',
  '/doorway/v1/requests',
  '/doorway/v1/requests/resolve',
  '/doorway/v1/browser-state/export',
  '/doorway/v1/browser-state/import',
] as const;

/** A refusal the listener gives outside the envelope. */
export type SignedRefusalCode =
  | 'SIGNATURE_REFUSED'
  | 'CLOCK_REFUSED'
  | 'WEB_ACCESS_CLOSED'
  | 'KEY_UNKNOWN'
  | 'BAD_ENVELOPE'
  | 'BODY_TOO_LARGE'
  | 'NOT_FOUND';

export const SIGNED_REFUSAL_STATUS: Readonly<Record<SignedRefusalCode, number>> = {
  SIGNATURE_REFUSED: 401,
  CLOCK_REFUSED: 401,
  WEB_ACCESS_CLOSED: 403,
  KEY_UNKNOWN: 409,
  BAD_ENVELOPE: 400,
  BODY_TOO_LARGE: 413,
  NOT_FOUND: 404,
};

/** Which step of the profile's verifier refused a request, as the `detail` of `SIGNATURE_REFUSED`. */
export type SignatureRefusalDetail =
  | 'WRONG_AUDIENCE'
  | 'UNKNOWN_KEY'
  | 'MALFORMED'
  | 'BAD_DIGEST'
  | 'BAD_SIGNATURE'
  | 'REPLAYED';

/**
 * The body of a refusal outside the envelope. It is signed whenever the
 * request carried a `sig1` signature to bind it to, and a client acts on one
 * only when it is signed.
 */
export interface SignedRefusal {
  readonly code: SignedRefusalCode;
  readonly error: string;
  readonly detail: string | null;
  /** The doorway's clock, with `CLOCK_REFUSED`. */
  readonly now?: number;
  /** The key the doorway holds, with `KEY_UNKNOWN`. */
  readonly key?: SignedKeyAnswer;
}

/** Why a signed listener that should be serving is not. */
export type SignedListenerReason = 'LISTEN_ADDRESS_MISSING' | 'LISTEN_FAILED' | 'ANSWER_KEY_UNREADABLE';

/**
 * The `signed_listener` member of the status. A client from before the
 * signed path reads `state` alone.
 */
export interface SignedListenerStatus {
  readonly state: 'OPEN' | 'CLOSED' | 'NOT_SERVING';
  readonly reason: SignedListenerReason | null;
  /** The host whose audience a machine's listener accepts, and null on the user's computer, which serves many. */
  readonly host_id: string | null;
  /** The public half of the key answers are signed with, as an `ssh-ed25519` line with no comment, or null when it cannot be read. */
  readonly answer_key: string | null;
}

/**
 * The body of `POST /doorway/v1/machine/web-access`, on the owner socket
 * alone. On a machine it names the workspace's host. On the user's computer
 * the header `X-Doorway-Host` names it, and the body holds the keys that may
 * sign for that workspace.
 */
export interface MachineWebAccessBody {
  readonly is_open: boolean;
  /** Required on a machine, and refused on the user's computer. */
  readonly host_id?: string;
  /** Required on the user's computer when `is_open`, as `ssh-ed25519` lines, and refused on a machine. */
  readonly owner_public_keys?: readonly string[];
}

export interface MachineWebAccessAnswer {
  readonly signed_listener: SignedListenerStatus;
}

/** How a machine keeps whether its workspace has web access, in `web_access.json` of its latchkey directory. */
export interface MachineWebAccessState {
  readonly is_open: boolean;
  readonly host_id: string;
}

/** How the user's computer keeps it for one host, in `web_access.json` of the host's directory. */
export interface HostWebAccessState {
  readonly is_open: boolean;
  readonly owner_public_keys: readonly string[];
}

export const WEB_ACCESS_STATE_FILENAME = 'web_access.json';

/**
 * The body of `POST /doorway/v1/machine/gateway-password`, on a machine's
 * owner socket alone. A machine that holds no password stores this one. One
 * that holds it changes nothing, and one that holds another refuses with
 * `PASSWORD_ALREADY_SET` (409).
 */
export interface MachineGatewayPasswordBody {
  /** 32 to 256 characters of the base64 alphabet. */
  readonly password: string;
}

export interface MachineGatewayPasswordAnswer {
  readonly agent_listener: AgentListenerStatus;
}

export const GATEWAY_PASSWORD_MIN_LENGTH = 32;
export const GATEWAY_PASSWORD_MAX_LENGTH = 256;
