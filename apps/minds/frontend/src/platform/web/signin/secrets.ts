// The three secrets the tab makes for one sign-in (section 4.2 of
// specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md). They live
// in the tab's memory and go with the sign-in. The connector is sent the
// digests of the two tokens, and never a token or the key.

import { bytesToBase64, randomBytes } from "../account/secretbox";

const SECRET_BYTES = 32;

const textEncoder = new TextEncoder();

export interface SignInSecrets {
  /** The key the sandbox's store is under, and the bundle and the browser
   * state as they travel: base64, as a latchkey key is. */
  readonly key: string;
  /** Admits the tab to the sandbox's service. */
  readonly controlToken: string;
  /** Admits the frame to the sandbox's Screen. */
  readonly screenToken: string;
  /** The lower-case hex SHA-256 of each token, which is all the connector is given. */
  readonly controlTokenSha256: string;
  readonly screenTokenSha256: string;
}

/** `bytes` as URL-safe base64 without padding. */
export function bytesToBase64Url(bytes: Uint8Array): string {
  return bytesToBase64(bytes)
    .replaceAll("+", "-")
    .replaceAll("/", "_")
    .replace(/=+$/, "");
}

/** The lower-case hex SHA-256 of a token, as a sandbox takes the digest of
 * the token a request carries: over the token's text. */
export async function tokenSha256(token: string): Promise<string> {
  const digest = new Uint8Array(
    await crypto.subtle.digest(
      "SHA-256",
      textEncoder.encode(token) as BufferSource,
    ),
  );
  return [...digest].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

export async function makeSignInSecrets(): Promise<SignInSecrets> {
  const controlToken = bytesToBase64Url(randomBytes(SECRET_BYTES));
  const screenToken = bytesToBase64Url(randomBytes(SECRET_BYTES));
  return {
    key: bytesToBase64(randomBytes(SECRET_BYTES)),
    controlToken,
    screenToken,
    controlTokenSha256: await tokenSha256(controlToken),
    screenTokenSha256: await tokenSha256(screenToken),
  };
}
