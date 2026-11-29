// The keys the tab reaches a workspace's machine with, read from the
// workspace's record: the key it signs requests with, the key the machine's
// doorway signs answers with, and the audience a request names.
//
// The signing key is the private key the record already holds for reaching
// the machine as root, by the layout of its host access. The answer key is a
// field of the record's encrypted part that whoever set the workspace up
// wrote (`doorway_answer_key`): the tab checks answers against that alone,
// and never asks the connector, whose word for the key is one a desktop may
// have replaced.

import {
  keypairFromSeed,
  parseOpensshEd25519PrivateKeyPem,
  sshFingerprint,
} from "../account/sshKey";
import type { Ed25519Keypair } from "../account/sshKey";
import { DOORWAY_ANSWER_KEY } from "../account/recordChanges";
import type { RecordSecrets } from "../account/recordSecrets";
import type {
  RecordResult,
  WorkspaceRecord,
} from "../account/workspaceRecords";
import { audienceOf } from "../signing/contract";
import { pinnedHostKeyFromLine } from "../signing/profile";
import type { PinnedHostKey } from "../signing/profile";

/** The file of a record's host access that holds the key for reaching the
 * machine as root, by the layout of the provider that made it. */
const SIGNING_KEY_FILE_BY_LAYOUT: Readonly<Record<string, string>> = {
  imbue_cloud: "ssh_key",
  vps: "vps_ssh_key",
  docker: "docker_ssh_key",
  lima: "root_ssh_key",
  modal: "modal_ssh_key",
};

export interface WorkspaceKeys {
  /** What a request names as the server it is for. */
  readonly audience: string;
  readonly signingKey: Ed25519Keypair;
  /** The signing key's fingerprint, which a request's signature names it by. */
  readonly signerKeyId: string;
  readonly answerKey: PinnedHostKey;
  /** The answer key as the record holds it, which tells one key from another. */
  readonly answerKeyLine: string;
}

export type WorkspaceKeysFailureCode = "NO_SIGNING_KEY" | "NO_ANSWER_KEY";

export type WorkspaceKeysResult =
  | { readonly ok: true; readonly keys: WorkspaceKeys }
  | {
      readonly ok: false;
      readonly code: WorkspaceKeysFailureCode;
      readonly detail: string;
    };

export interface WorkspaceKeysDeps {
  /** A workspace's record: as last listed, or, with `isFresh`, as the
   * connector answers it now. Null for a workspace the account has no record
   * of, and for a list that could not be read. */
  readonly recordOf: (
    workspaceId: string,
    options: { readonly isFresh: boolean },
  ) => Promise<WorkspaceRecord | null>;
  /** The contents of a record's encrypted part. */
  readonly secretsOf: (
    record: WorkspaceRecord,
  ) => Promise<RecordResult<RecordSecrets | null>>;
}

export interface WorkspaceKeysReader {
  /** The keys of a workspace. `isFresh` reads its record from the connector
   * again first, for a caller that met an answer the keys it had did not
   * explain. */
  load(
    workspaceId: string,
    options?: { readonly isFresh?: boolean },
  ): Promise<WorkspaceKeysResult>;
}

function failed(
  code: WorkspaceKeysFailureCode,
  detail: string,
): WorkspaceKeysResult {
  return { ok: false, code, detail };
}

function isJsonObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** The private key a record's encrypted part holds for reaching the machine
 * as root, or null when it holds none. A record with no host access is one
 * the web created, which holds the key alone. */
export function signingKeyPemOf(secrets: RecordSecrets): string | null {
  const hostAccess = secrets["host_access"];
  const plainKey = secrets["ssh_private_key"];
  if (!isJsonObject(hostAccess))
    return typeof plainKey === "string" ? plainKey : null;
  const layout = hostAccess["layout"];
  const fileName =
    typeof layout === "string" &&
    Object.hasOwn(SIGNING_KEY_FILE_BY_LAYOUT, layout)
      ? SIGNING_KEY_FILE_BY_LAYOUT[layout]
      : null;
  if (fileName === null) return null;
  const files = hostAccess["files"];
  const file = isJsonObject(files) ? files[fileName] : undefined;
  if (typeof file === "string") return file;
  // An Imbue Cloud record holds the same key outside its host access too.
  return layout === "imbue_cloud" && typeof plainKey === "string"
    ? plainKey
    : null;
}

async function keysFrom(
  record: WorkspaceRecord,
  secrets: RecordSecrets,
): Promise<WorkspaceKeysResult> {
  const pem = signingKeyPemOf(secrets);
  if (pem === null)
    return failed(
      "NO_SIGNING_KEY",
      "the workspace's record holds no key for its machine",
    );
  let signingKey: Ed25519Keypair;
  try {
    signingKey = await keypairFromSeed(parseOpensshEd25519PrivateKeyPem(pem));
  } catch (error) {
    return failed(
      "NO_SIGNING_KEY",
      `the key the workspace's record holds for its machine cannot sign: ${error instanceof Error ? error.message : String(error)}`,
    );
  }
  const answerKeyLine = secrets[DOORWAY_ANSWER_KEY];
  if (typeof answerKeyLine !== "string" || answerKeyLine.trim() === "")
    return failed(
      "NO_ANSWER_KEY",
      "the workspace's record names no key its machine's answers are signed with",
    );
  let answerKey: PinnedHostKey;
  try {
    answerKey = await pinnedHostKeyFromLine(answerKeyLine);
  } catch (error) {
    return failed(
      "NO_ANSWER_KEY",
      `the answer key the workspace's record names cannot be read: ${error instanceof Error ? error.message : String(error)}`,
    );
  }
  return {
    ok: true,
    keys: {
      audience: audienceOf(record.host_id),
      signingKey,
      signerKeyId: await sshFingerprint(signingKey.publicKey),
      answerKey,
      answerKeyLine: answerKeyLine.trim(),
    },
  };
}

export function createWorkspaceKeys(
  deps: WorkspaceKeysDeps,
): WorkspaceKeysReader {
  // The keys read of each workspace, with the encrypted part they were read
  // from: a record that still holds that part holds those keys. The part is
  // opened for every load all the same, so that a tab that has lost the
  // account's data key signs with nothing it read while it held one.
  const held = new Map<
    string,
    {
      readonly encrypted: string;
      readonly hostId: string;
      readonly keys: WorkspaceKeys;
    }
  >();

  return {
    async load(workspaceId, options) {
      const record = await deps.recordOf(workspaceId, {
        isFresh: options?.isFresh === true,
      });
      if (record === null)
        return failed(
          "NO_SIGNING_KEY",
          "the account's record of the workspace could not be read",
        );
      const encrypted = record.encrypted_secrets ?? null;
      if (encrypted === null)
        return failed(
          "NO_SIGNING_KEY",
          "the workspace's record has no encrypted part",
        );
      const secrets = await deps.secretsOf(record);
      if (!secrets.ok) {
        held.delete(workspaceId);
        return failed(
          "NO_SIGNING_KEY",
          secrets.failure.kind === "REQUEST_FAILED"
            ? "the workspace's record could not be opened"
            : secrets.failure.message,
        );
      }
      if (secrets.value === null)
        return failed(
          "NO_SIGNING_KEY",
          "the workspace's record has no encrypted part",
        );
      const kept = held.get(workspaceId);
      if (
        kept !== undefined &&
        kept.encrypted === encrypted &&
        kept.hostId === record.host_id
      )
        return { ok: true, keys: kept.keys };
      const read = await keysFrom(record, secrets.value);
      if (read.ok)
        held.set(workspaceId, {
          encrypted,
          hostId: record.host_id,
          keys: read.keys,
        });
      else held.delete(workspaceId);
      return read;
    },
  };
}
