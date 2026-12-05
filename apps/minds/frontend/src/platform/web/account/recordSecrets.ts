// The encrypted part of a workspace record: a JSON object, encrypted under
// the account's data key. It is read and written whole, as the object the
// other client stored, so that a field this build does not know is still
// there after it writes (imbue/minds/desktop_client/workspace_record_changes.py
// has the rules by which its fields change).
//
// A part names, inside what is encrypted, the record it was sealed for, in
// the member `sealed_for`: the connector stores a part and cannot read one
// that is under a master password's key, but it could answer one on another
// record than its own, so a part opened on any other record is taken as
// unreadable (imbue/minds/desktop_client/sealed_blob_binding.py is the
// desktop's half, and `secrets-encryption-cases.json` holds both to the same
// cases).

import { isJsonObject } from "../../result";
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

/** The member of a part that names the record it was sealed for. */
export const SEALED_FOR_KEY = "sealed_for";

const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder();

/** The provider a part names the workspace as on when it was first sealed,
 * or null when it names none. */
export function providerKindSealedIn(secrets: RecordSecrets): string | null {
  const sealedFor = secrets[SEALED_FOR_KEY];
  const providerKind = isJsonObject(sealedFor)
    ? sealedFor["provider_kind"]
    : null;
  return typeof providerKind === "string" ? providerKind : null;
}

/** A part naming the record it is about to be sealed for. `workspaceId` is
 * null for a part sealed before its workspace has an id, which a create
 * does. `providerKind` is the provider the record names now, which a part
 * that names none yet takes: the provider a part already names is kept,
 * since the record's own field is the connector's to answer. */
export function recordPartSealedFor(
  secrets: RecordSecrets,
  userId: string,
  workspaceId: string | null,
  providerKind: string,
): RecordSecrets {
  return {
    ...secrets,
    [SEALED_FOR_KEY]: {
      user_id: userId,
      workspace_id: workspaceId,
      provider_kind: providerKindSealedIn(secrets) ?? providerKind,
    },
  };
}

/** Whether a part, once opened, is one for this account's record of this
 * workspace. A part that names an account and no workspace was sealed for a
 * workspace that was being created, and is any record's of that account
 * until a client writes it again. */
export function isRecordPartSealedFor(
  secrets: RecordSecrets,
  userId: string,
  workspaceId: string,
): boolean {
  // CLEANUP: take a part that names no row as one sealed for another, once no
  // desktop from before `sealed_for` is supported (minds-v0.10.8 is the last
  // such release) and the parts of the accounts that had a master password
  // before then have been written again.
  if (!Object.hasOwn(secrets, SEALED_FOR_KEY)) return true;
  const sealedFor = secrets[SEALED_FOR_KEY];
  if (!isJsonObject(sealedFor) || sealedFor["user_id"] !== userId) return false;
  const sealedWorkspaceId = sealedFor["workspace_id"] ?? null;
  return sealedWorkspaceId === workspaceId || sealedWorkspaceId === null;
}

/** A part's own contents, without the record it names. */
export function withoutSealedFor(secrets: RecordSecrets): RecordSecrets {
  return Object.fromEntries(
    Object.entries(secrets).filter(([name]) => name !== SEALED_FOR_KEY),
  );
}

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
