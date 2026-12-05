// The request by which a client changes an account's data key, as the
// desktop's backend builds it in imbue/minds/desktop_client/master_password.py.
// A change of key is one request to the connector (`POST /sync/rekey`) that
// replaces the account's key bundle and every sealed blob together, or changes
// nothing. It is built from the connector's own listing of the account's
// sealed blobs (`GET /sync/sealed-blobs`), each row at the revision it was
// listed at, and names the key its blobs are sealed under. It is built again
// when the connector answers that it was built for a state the account has
// left: the blobs moved meanwhile, or the key it names is not the one the
// rekey would leave the account with.
//
// The connector can derive an account's default key, so it could store a blob
// of its own making under one. A set would seal such a blob under the new key,
// and every device would then take it for what the master password protects.
// So a set tries the default key only where a client seals under it, which is
// the part of an Imbue Cloud record, and leaves any other blob that is under
// it as stored.
//
// `rekey-cases.json` at the front end's root holds the cases both
// implementations are tested against.

import type { components } from "../../../generated/connector";
import { connectorResult } from "../../connector/api";
import type { ConnectorApi } from "../../connector/api";
import { connectorFailureOf } from "../../connector/failure";
import type { ClientResult, JsonObject, RequestOutcome } from "../../result";
import { holdsOwnStorageCredentials } from "../../workspace/resticEnv";
import { isImbueCloudProviderKind } from "./recordChanges";
import { providerKindSealedIn } from "./recordSecrets";
import {
  aeadDecrypt,
  aeadEncrypt,
  base64ToBytes,
  bytesToBase64,
  keyCheckOf,
  MalformedCiphertextError,
  WrongPasswordOrCorruptDataError,
} from "./secretbox";
import type { KeyBundle } from "./secretbox";

/** How many times a rekey the connector refuses as built for a state the
 * account has left is built again: its sealed blobs moved, or the default key
 * it names was replaced, so the blobs are listed and the default key is read
 * afresh. */
export const REKEY_REBUILD_LIMIT = 3;

const REFUSED_STATUS = 409;
const BUNDLE_CHANGED_CODE = "bundle_changed";
const KEY_NOT_CURRENT_CODE = "key_not_current";
const BLOBS_CHANGED_CODE = "blobs_changed";
const MASTER_PASSWORD_REQUIRED_CODE = "master_password_required";

/** Every sealed blob an account holds, as the connector lists them. */
export type SealedBlobs = components["schemas"]["SealedBlobsResponse"];

export type RekeyRequest = components["schemas"]["RekeyRequest"];

/** Rows that hold a sealed blob, by what names each. */
export interface SealedBlobKeys {
  /** Records, by workspace id. */
  readonly workspaceIds: readonly string[];
  readonly documents: readonly {
    readonly kind: string;
    readonly docId: string;
  }[];
}

/** The keys a rekey is built with. */
export interface RekeyKeys {
  /** The keys the client tries on each blob, in order. */
  readonly openingKeys: readonly Uint8Array[];
  /** The account's default key, which a set tries on the part of an Imbue
   * Cloud record that none of `openingKeys` opens, and on no other blob. Null
   * to try none. */
  readonly defaultKeyForImbueCloudParts: Uint8Array | null;
  /** The key every blob that opens is sealed under again. */
  readonly newKey: Uint8Array;
}

function isJsonObject(value: unknown): value is JsonObject {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** Whether any row is named. */
export function hasSealedBlobKeys(keys: SealedBlobKeys): boolean {
  return keys.workspaceIds.length > 0 || keys.documents.length > 0;
}

/** What a sealed blob holds, or null when none of `openingKeys` opens it. */
async function openedBlob(
  encodedBlob: string,
  openingKeys: readonly Uint8Array[],
): Promise<Uint8Array | null> {
  let blob: Uint8Array;
  try {
    blob = base64ToBytes(encodedBlob);
  } catch {
    return null;
  }
  for (const key of openingKeys) {
    try {
      return await aeadDecrypt(key, blob);
    } catch (error) {
      if (
        error instanceof WrongPasswordOrCorruptDataError ||
        error instanceof MalformedCiphertextError
      )
        continue;
      throw error;
    }
  }
  return null;
}

/** Whether a record's encrypted part is one only a master password may
 * protect: the part of a record that is not an Imbue Cloud record, by the
 * record's own field or by the provider the part itself names, and the part
 * of an Imbue Cloud record that holds backup credentials for storage of the
 * user's own. The record's field is the connector's to answer, so a part
 * that was sealed for a workspace on another provider stays protected
 * material whatever that field says now. A part that none of `openingKeys`
 * opens, or that does not read, is judged by the field alone. */
async function isRecordPartProtectedMaterial(
  record: SealedBlobs["records"][number],
  openingKeys: readonly Uint8Array[],
): Promise<boolean> {
  if (!isImbueCloudProviderKind(record.provider_kind)) return true;
  const plaintext = await openedBlob(record.encrypted_secrets, openingKeys);
  if (plaintext === null) return false;
  let secrets: unknown;
  try {
    secrets = JSON.parse(new TextDecoder().decode(plaintext));
  } catch {
    return false;
  }
  if (!isJsonObject(secrets)) return false;
  const sealedProviderKind = providerKindSealedIn(secrets);
  if (
    sealedProviderKind !== null &&
    !isImbueCloudProviderKind(sealedProviderKind)
  )
    return true;
  const { restic_env: envInUse, restic_env_archived: archived } = secrets;
  return holdsOwnStorageCredentials(
    typeof envInUse === "string" ? envInUse : null,
    isJsonObject(archived)
      ? Object.values(archived).filter((env) => typeof env === "string")
      : [],
  );
}

/** What, among an account's sealed blobs, only a master password may
 * protect: every document's payload and every record's part that is
 * protected material, destroyed records included. `openingKeys` are tried on
 * a record's part, in order. The connector cannot read a part, so what a
 * part itself says is a rule only a client keeps. */
export async function findRemovalBlockers(
  blobs: SealedBlobs,
  openingKeys: readonly Uint8Array[],
): Promise<SealedBlobKeys> {
  const isBlocking = await Promise.all(
    blobs.records.map((record) =>
      isRecordPartProtectedMaterial(record, openingKeys),
    ),
  );
  return {
    workspaceIds: blobs.records
      .filter((_record, index) => isBlocking[index])
      .map((record) => record.workspace_id),
    documents: blobs.documents.map((document) => ({
      kind: document.kind,
      docId: document.doc_id,
    })),
  };
}

/** Whether what a record's part holds names no provider other than Imbue
 * Cloud as the one it was sealed for. A part from before parts named their
 * records names none. What does not read as a part names nothing that can be
 * judged, and is not one. */
function isSealedForNoProviderButImbueCloud(plaintext: Uint8Array): boolean {
  let secrets: unknown;
  try {
    secrets = JSON.parse(
      new TextDecoder("utf-8", { fatal: true }).decode(plaintext),
    );
  } catch {
    return false;
  }
  if (!isJsonObject(secrets)) return false;
  const sealedProviderKind = providerKindSealedIn(secrets);
  return (
    sealedProviderKind === null || isImbueCloudProviderKind(sealedProviderKind)
  );
}

/** What a record's part holds, or null when no key the rekey may try on it
 * opens it. The default key is tried only on a part the listing names as an
 * Imbue Cloud record's, and the part it opens is taken as opened only when
 * the part itself names no other provider: the listing's field is the
 * connector's to answer. */
async function openedRecordPart(
  record: SealedBlobs["records"][number],
  keys: RekeyKeys,
): Promise<Uint8Array | null> {
  const plaintext = await openedBlob(
    record.encrypted_secrets,
    keys.openingKeys,
  );
  if (
    plaintext !== null ||
    keys.defaultKeyForImbueCloudParts === null ||
    !isImbueCloudProviderKind(record.provider_kind)
  )
    return plaintext;
  const underDefaultKey = await openedBlob(record.encrypted_secrets, [
    keys.defaultKeyForImbueCloudParts,
  ]);
  return underDefaultKey !== null &&
    isSealedForNoProviderButImbueCloud(underDefaultKey)
    ? underDefaultKey
    : null;
}

/** What a sealed blob holds sealed under `newKey`, or null for a blob that
 * did not open. */
async function sealedUnder(
  newKey: Uint8Array,
  plaintext: Uint8Array | null,
): Promise<string | null> {
  return plaintext === null
    ? null
    : bytesToBase64(await aeadEncrypt(newKey, plaintext));
}

/** The rekey that seals every blob of `blobs` under the new key, each row at
 * the revision it was listed at.
 *
 * `expectedWrappedDek` is the wrapped key of the bundle the connector is
 * expected to store, or null when it is expected to store none. `bundle` is
 * the bundle the account is to be left with, or null to leave it with none.
 *
 * A blob that does not open is listed with no new blob, and the connector
 * leaves it as stored: it was unreadable before and is unreadable after. So
 * is a blob that only the default key opens, where a set does not try that
 * key on it. What a blob holds is sealed again as it is, the row it names
 * included. The request names the new key by its check value, as the key its
 * blobs are sealed under. */
export async function buildRekeyRequest(
  blobs: SealedBlobs,
  keys: RekeyKeys,
  expectedWrappedDek: string | null,
  bundle: KeyBundle | null,
): Promise<RekeyRequest> {
  return {
    expected_wrapped_dek: expectedWrappedDek,
    // `updated_at` is the connector's own stamp, which a request leaves out.
    bundle: bundle as RekeyRequest["bundle"],
    records: await Promise.all(
      blobs.records.map(async (record) => ({
        workspace_id: record.workspace_id,
        revision: record.revision,
        encrypted_secrets: await sealedUnder(
          keys.newKey,
          await openedRecordPart(record, keys),
        ),
      })),
    ),
    documents: await Promise.all(
      blobs.documents.map(async (document) => ({
        kind: document.kind,
        doc_id: document.doc_id,
        revision: document.revision,
        encrypted_payload: await sealedUnder(
          keys.newKey,
          await openedBlob(document.encrypted_payload, keys.openingKeys),
        ),
      })),
    ),
    sealing_key_check: await keyCheckOf(keys.newKey),
  };
}

/** What a listing of the account's sealed blobs calls for: the rekey to
 * send, or what stands in the way of sending one. */
export type RekeyPlan =
  | { readonly kind: "SEND"; readonly request: RekeyRequest }
  | { readonly kind: "BLOCKED"; readonly blockers: SealedBlobKeys };

/** How an account's rekey ended.
 *
 * - `ACCEPTED`: the bundle and every blob were replaced together, by a
 *   request built with `defaultKey`.
 * - `BUNDLE_CHANGED`: the stored bundle is not the one the rekey expected.
 * - `BLOCKED`: nothing was sent, or the connector refused it, because the
 *   account would be left holding what only a master password may protect.
 * - `KEY_NOT_CURRENT`: the last of the requests was still refused for the key
 *   it names.
 * - `BLOBS_KEPT_CHANGING`: the blobs were still moving after every rebuilt
 *   request.
 *
 * Nothing was changed in any case but the first. */
export type RekeyEnd =
  | { readonly kind: "ACCEPTED"; readonly defaultKey: Uint8Array }
  | { readonly kind: "BUNDLE_CHANGED" }
  | { readonly kind: "BLOCKED"; readonly blockers: SealedBlobKeys }
  | { readonly kind: "KEY_NOT_CURRENT" }
  | { readonly kind: "BLOBS_KEPT_CHANGING" }
  | { readonly kind: "REQUEST_FAILED"; readonly outcome: RequestOutcome };

/** The rows a refusal of the rekey names. */
function namedSealedBlobs(fields: JsonObject): SealedBlobKeys {
  const records: unknown = fields["records"];
  const documents: unknown = fields["documents"];
  return {
    workspaceIds: (Array.isArray(records) ? records : [])
      .filter(isJsonObject)
      .map((record) => record["workspace_id"])
      .filter((workspaceId) => typeof workspaceId === "string"),
    documents: (Array.isArray(documents) ? documents : [])
      .filter(isJsonObject)
      .flatMap((document) => {
        const { kind, doc_id: docId } = document;
        return typeof kind === "string" && typeof docId === "string"
          ? [{ kind, docId }]
          : [];
      }),
  };
}

/** Send a rekey built from the account's sealed blobs, building it again
 * each time the connector answers that it was built for a state the account
 * has left, up to `REKEY_REBUILD_LIMIT` times. That is a request whose
 * listing the blobs have moved from, and one that names a key other than the
 * key the rekey would leave the account with: the default key of a removal,
 * where a rotation of the connector's secret replaced it after it was read.
 *
 * `readDefaultKey` answers the account's default key, and is asked for each
 * request, so a set opens the blobs with, and a removal seals them under,
 * the default key the connector answers when that request is built. `plan`
 * answers what a listing calls for with that default key. */
export async function rekeyUntilAccepted(
  api: ConnectorApi,
  readDefaultKey: () => Promise<ClientResult<Uint8Array>>,
  plan: (blobs: SealedBlobs, defaultKey: Uint8Array) => Promise<RekeyPlan>,
): Promise<RekeyEnd> {
  let isLastRefusedForItsKey = false;
  for (let attempt = 0; attempt <= REKEY_REBUILD_LIMIT; attempt++) {
    const defaultKey = await readDefaultKey();
    if (!defaultKey.ok) return { kind: "REQUEST_FAILED", outcome: defaultKey };
    const listed = await connectorResult(api.GET("/sync/sealed-blobs"));
    if (!listed.ok) return { kind: "REQUEST_FAILED", outcome: listed };
    const planned = await plan(listed.body, defaultKey.body);
    if (planned.kind === "BLOCKED") return planned;
    const sent = await connectorResult(
      api.POST("/sync/rekey", { body: planned.request }),
    );
    if (sent.ok) return { kind: "ACCEPTED", defaultKey: defaultKey.body };
    const refusal = connectorFailureOf(sent);
    if (sent.status !== REFUSED_STATUS)
      return { kind: "REQUEST_FAILED", outcome: sent };
    if (
      refusal.code === BLOBS_CHANGED_CODE ||
      refusal.code === KEY_NOT_CURRENT_CODE
    ) {
      isLastRefusedForItsKey = refusal.code === KEY_NOT_CURRENT_CODE;
      continue;
    }
    if (refusal.code === BUNDLE_CHANGED_CODE) return { kind: "BUNDLE_CHANGED" };
    if (refusal.code === MASTER_PASSWORD_REQUIRED_CODE)
      return { kind: "BLOCKED", blockers: namedSealedBlobs(refusal.fields) };
    return { kind: "REQUEST_FAILED", outcome: sent };
  }
  return isLastRefusedForItsKey
    ? { kind: "KEY_NOT_CURRENT" }
    : { kind: "BLOBS_KEPT_CHANGING" };
}
