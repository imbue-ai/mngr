// The encrypted part of a workspace record: a JSON object, encrypted under
// the account's data key. It is read and written whole, as the object the
// other client stored, so that a field this build does not know is still
// there after it writes (imbue/minds/desktop_client/workspace_record_changes.py
// has the rules by which its fields change).

import type { JsonObject } from "../../result";
import {
  aeadDecrypt,
  aeadEncrypt,
  base64ToBytes,
  bytesToBase64,
} from "./secretbox";

/** The decrypted contents of a record's encrypted part, with every field it
 * holds. */
export type RecordSecrets = JsonObject;

/** A record's encrypted part that this tab's key does not open, or that is
 * not a JSON object once opened. No action can be applied to it, since
 * writing it again would replace what another client stored. */
export class UnreadableRecordSecretsError extends Error {}

const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder();

function compareByCodePoint(left: string, right: string): number {
  const leftPoints = Array.from(left, (char) => char.codePointAt(0) ?? 0);
  const rightPoints = Array.from(right, (char) => char.codePointAt(0) ?? 0);
  const sharedLength = Math.min(leftPoints.length, rightPoints.length);
  for (let i = 0; i < sharedLength; i++) {
    if (leftPoints[i] !== rightPoints[i]) return leftPoints[i] - rightPoints[i];
  }
  return leftPoints.length - rightPoints.length;
}

function sortedCompactJson(value: unknown): string {
  if (Array.isArray(value)) {
    return `[${value.map(sortedCompactJson).join(",")}]`;
  }
  if (value !== null && typeof value === "object") {
    const members = Object.entries(value)
      .filter(([, member]) => member !== undefined)
      .sort(([left], [right]) => compareByCodePoint(left, right))
      .map(
        ([key, member]) =>
          `${JSON.stringify(key)}:${sortedCompactJson(member)}`,
      );
    return `{${members.join(",")}}`;
  }
  return JSON.stringify(value) ?? "null";
}

/** The text that is encrypted: the object's keys sorted at every depth, no
 * spaces, and nothing outside ASCII, which is what the desktop writes
 * (Python's `json.dumps(..., sort_keys=True, separators=(",", ":"))`). */
export function serializeRecordSecrets(secrets: RecordSecrets): string {
  return sortedCompactJson(secrets).replace(
    /[\u007f-\uffff]/g,
    (char) => `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`,
  );
}

/** The value a record's `encrypted_secrets` carries for these contents. */
export async function encryptRecordSecrets(
  dek: Uint8Array,
  secrets: RecordSecrets,
): Promise<string> {
  const blob = await aeadEncrypt(
    dek,
    textEncoder.encode(serializeRecordSecrets(secrets)),
  );
  return bytesToBase64(blob);
}

/** The contents of a record's `encrypted_secrets`. Throws
 * `UnreadableRecordSecretsError` when they cannot be read. */
export async function decryptRecordSecrets(
  dek: Uint8Array,
  encryptedB64: string,
): Promise<RecordSecrets> {
  let plaintext: string;
  try {
    plaintext = textDecoder.decode(
      await aeadDecrypt(dek, base64ToBytes(encryptedB64)),
    );
  } catch (error) {
    throw new UnreadableRecordSecretsError(
      `could not decrypt the record's secrets: ${error instanceof Error ? error.message : String(error)}`,
    );
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(plaintext);
  } catch {
    throw new UnreadableRecordSecretsError("the record's secrets are not JSON");
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new UnreadableRecordSecretsError(
      "the record's secrets are not a JSON object",
    );
  }
  return parsed as RecordSecrets;
}
