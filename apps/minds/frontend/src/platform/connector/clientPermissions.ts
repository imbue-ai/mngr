// What an account decided each of its workspaces' pages may use of the user's
// computer (the microphone), where Studio has no computer of the user's to keep
// it on: Imbue Studio on the web (specs/workspace-microphone-permission/spec.md,
// D19). They are the account's documents of kind `client_permissions` at the
// connector, one for each workspace, so an answer follows the account to every
// browser and computer the web is used on. The desktop app keeps its own
// answers on each computer and never reads these.
//
// A document's metadata is the record a desktop keeps for a workspace
// (`WorkspaceInstallSettings` in desktop_client/settings/schema.py), in plain
// text: `{ settings_format, client_permissions: { <permission>: <decision> } }`.
// A write is built on the document as stored, and built again on the document
// the connector answers when it refuses one because the document moved.

import type { components } from "../../generated/connector";
import type {
  ClientPermissionDecision,
  UiClientPermissionRow,
  UiClientPermissions,
} from "../../generated/ui";
import type { ComputerClientPermissions } from "../computer/clientPermissions";
import { ended, moved, writeRebuildingOnRefusal } from "../rebuiltWrite";
import type {
  ClientResult,
  Fetcher,
  JsonObject,
  RequestOutcome,
} from "../result";
import { connectorResult, createConnectorApi } from "./api";
import { connectorFailureOf } from "./failure";

type AccountDocument = components["schemas"]["AccountDocumentModel"];
type Failure = { ok: false } & RequestOutcome;

/** A workspace's decisions, by permission name. */
export type ClientPermissionDecisions = Readonly<
  Record<string, ClientPermissionDecision>
>;

export interface ConnectorClientPermissions {
  /** The decisions held for a workspace, as the connector was last read; none
   * for a workspace the account never answered for. */
  held(workspaceId: string): ClientPermissionDecisions;
  /** Whether the connector has answered the decisions at all. */
  isRead(): boolean;
  /** Read the decisions again when the last read, answered or failed, is
   * older than `maxAgeMs`, or there was none; a younger one's outcome is
   * answered again. A failure leaves what is held as it was. */
  read(maxAgeMs?: number): Promise<Failure | null>;
  /** Store one decision for a workspace, or with null clear it; a record left
   * with no decision is removed. Answers whether anything was written. */
  write(
    workspaceId: string,
    permission: string,
    decision: ClientPermissionDecision | null,
  ): Promise<ClientResult<{ isWritten: boolean }>>;
}

export const CLIENT_PERMISSIONS_KIND = "client_permissions";
const RECORD_KEY = "client_permissions";
const ACTIVE_STATE = "active";
const DELETED_STATE = "deleted";
/** The newest shape of the record this build writes; one at a higher one is
 * read, and never written, as a desktop treats its own record. */
const SUPPORTED_SETTINGS_FORMAT = 1;
/** The newest format of an account document this build writes. */
const SUPPORTED_DOCUMENT_FORMAT = 1;
const DECISIONS: readonly string[] = ["granted", "denied", "ask"];

const HTTP_CONFLICT = 409;
const REVISION_CONFLICT_CODE = "revision_conflict";
const DOCUMENT_FORMAT_TOO_NEW_CODE = "document_format_too_new";

function isMap(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isDocument(raw: unknown): raw is AccountDocument {
  if (!isMap(raw)) return false;
  return (
    typeof raw.doc_id === "string" &&
    typeof raw.revision === "number" &&
    typeof raw.state === "string"
  );
}

function isLive(document: AccountDocument | null): document is AccountDocument {
  return document !== null && document.state === ACTIVE_STATE;
}

/** The decisions a record holds; one this build cannot read is dropped. */
function decisionsOf(
  metadata: JsonObject | null | undefined,
  workspaceId: string,
): ClientPermissionDecisions {
  const stored = metadata?.[RECORD_KEY];
  if (!isMap(stored)) return {};
  const decisions: Record<string, ClientPermissionDecision> = {};
  for (const [permission, decision] of Object.entries(stored)) {
    if (typeof decision === "string" && DECISIONS.includes(decision))
      decisions[permission] = decision as ClientPermissionDecision;
    else
      console.warn(
        `[client-permissions] skipping the unreadable ${permission} decision of ${workspaceId}`,
      );
  }
  return decisions;
}

function refusal(
  status: number,
  error: string,
  code: string | null,
  answeredBy?: RequestOutcome["answeredBy"],
): Failure {
  return {
    ok: false,
    status,
    body: code === null ? { error } : { error, code },
    ...(answeredBy === undefined ? {} : { answeredBy }),
  };
}

function writtenByNewerClient(): Failure {
  return refusal(
    HTTP_CONFLICT,
    "This workspace's permissions were saved by a newer version of Imbue Studio and can only be changed there.",
    "too_new",
  );
}

function notSaved(outcome: RequestOutcome): Failure {
  if (outcome.status === 0) return { ok: false, ...outcome };
  const said = connectorFailureOf(outcome);
  return refusal(
    outcome.status,
    `Could not save the change to this workspace's permissions: ${said.message || `HTTP ${outcome.status}`}`,
    said.code,
    outcome.answeredBy,
  );
}

/** The decisions of the account `fetcher` reaches the connector as. */
export function createConnectorClientPermissions(
  fetcher: Fetcher,
  now: () => number = () => Date.now(),
): ConnectorClientPermissions {
  const api = createConnectorApi(fetcher);
  // Every document the connector answered, the removed ones included: a write
  // over one of those is built on its revision.
  let documents = new Map<string, AccountDocument>();
  let hasBeenRead = false;
  // How often a write changed what is held, so a read that was out meanwhile
  // keeps the newer document.
  let changeCount = 0;
  let readsSent = 0;
  let heldReadNumber = 0;
  // How the last read ended and when: a failure stands as long as an answer
  // does, so that whoever reads often asks a failing connector no more often.
  let lastRead: { atMs: number; failure: Failure | null } | null = null;

  async function readNow(): Promise<Failure | null> {
    const failure = await readDocuments();
    lastRead = { atMs: now(), failure };
    return failure;
  }

  async function readDocuments(): Promise<Failure | null> {
    const changesBefore = changeCount;
    readsSent += 1;
    const readNumber = readsSent;
    const listed = await connectorResult(
      api.GET("/sync/documents/{kind}", {
        params: { path: { kind: CLIENT_PERMISSIONS_KIND } },
      }),
    );
    if (!listed.ok) return listed;
    const answer: { documents?: unknown } | null | undefined = listed.body;
    if (!Array.isArray(answer?.documents))
      return refusal(
        502,
        "Imbue Cloud answered your workspaces' permissions in a form this page cannot read.",
        null,
        "upstream",
      );
    if (readNumber < heldReadNumber) return null;
    heldReadNumber = readNumber;
    const read = new Map<string, AccountDocument>();
    for (const raw of answer.documents)
      if (isDocument(raw)) read.set(raw.doc_id, raw);
    if (changeCount !== changesBefore)
      for (const [workspaceId, document] of documents) {
        const answered = read.get(workspaceId);
        if (answered === undefined || answered.revision < document.revision)
          read.set(workspaceId, document);
      }
    documents = read;
    hasBeenRead = true;
    return null;
  }

  return {
    held(workspaceId) {
      const document = documents.get(workspaceId) ?? null;
      return isLive(document)
        ? decisionsOf(document.metadata, workspaceId)
        : {};
    },

    isRead: () => hasBeenRead,

    read: async (maxAgeMs = 0) =>
      lastRead !== null && now() - lastRead.atMs < maxAgeMs
        ? lastRead.failure
        : readNow(),

    write: async (workspaceId, permission, decision) => {
      if (!hasBeenRead) {
        const failure = await readNow();
        if (failure !== null) return notSaved(failure);
      }
      return writeRebuildingOnRefusal<
        AccountDocument | null,
        ClientResult<{ isWritten: boolean }>
      >(
        documents.get(workspaceId) ?? null,
        async (current) => {
          if ((current?.document_format ?? 0) > SUPPORTED_DOCUMENT_FORMAT)
            return ended(writtenByNewerClient());
          const kept: JsonObject = isLive(current)
            ? (current.metadata ?? {})
            : {};
          const format = kept["settings_format"];
          if (typeof format === "number" && format > SUPPORTED_SETTINGS_FORMAT)
            return ended(writtenByNewerClient());
          // A decision this build cannot read, or a permission it does not
          // declare, is another client's, and stays.
          const storedRecord = isMap(kept[RECORD_KEY]) ? kept[RECORD_KEY] : {};
          const record: Record<string, unknown> = { ...storedRecord };
          if (decision === null) delete record[permission];
          else record[permission] = decision;
          const isEmpty = Object.keys(record).length === 0;
          if (isEmpty && !isLive(current))
            return ended({ ok: true, status: 200, body: { isWritten: false } });
          const stamp = new Date(now()).toISOString();
          const written = await connectorResult(
            api.PUT("/sync/documents/{kind}/{doc_id}", {
              params: {
                path: { kind: CLIENT_PERMISSIONS_KIND, doc_id: workspaceId },
              },
              // The stamps are the connector's own; it ignores what a request
              // sends for them.
              body: {
                kind: CLIENT_PERMISSIONS_KIND,
                doc_id: workspaceId,
                document_format: SUPPORTED_DOCUMENT_FORMAT,
                revision: (current?.revision ?? 0) + 1,
                state: isEmpty ? DELETED_STATE : ACTIVE_STATE,
                metadata: isEmpty
                  ? kept
                  : {
                      ...kept,
                      settings_format: SUPPORTED_SETTINGS_FORMAT,
                      [RECORD_KEY]: record,
                    },
                created_at: current?.created_at ?? stamp,
                updated_at: stamp,
              },
            }),
          );
          if (written.ok) {
            changeCount += 1;
            documents.set(workspaceId, written.body);
            return ended({
              ok: true,
              status: written.status,
              body: { isWritten: true },
            });
          }
          const failure = connectorFailureOf(written);
          if (written.status !== HTTP_CONFLICT) return ended(notSaved(written));
          if (failure.code === DOCUMENT_FORMAT_TOO_NEW_CODE)
            return ended(writtenByNewerClient());
          if (failure.code !== REVISION_CONFLICT_CODE)
            return ended(notSaved(written));
          const answered = failure.fields["stored"];
          if (!isDocument(answered) && current === null)
            return ended(notSaved(written));
          const storedNow = isDocument(answered) ? answered : null;
          changeCount += 1;
          if (storedNow === null) documents.delete(workspaceId);
          else documents.set(workspaceId, storedNow);
          return moved(storedNow);
        },
        () =>
          refusal(
            HTTP_CONFLICT,
            "This workspace's permissions kept changing while they were saved; the change was not saved. Try again.",
            "conflict",
          ),
      );
    },
  };
}

/** What the Client permissions section says of each permission, as the
 * desktop's routes say it (desktop_client/ui_api_client_permissions.py). */
const SECTION_COPY: readonly Pick<
  UiClientPermissionRow,
  "permission" | "label" | "description"
>[] = [
  {
    permission: "microphone",
    label: "Microphone",
    description:
      "Listen to an audio input: the built-in mic, a headset, a USB interface.",
  },
];

/** What a permission the workspace holds no decision for resolves to: the
 * Imbue default, which asks. */
const DEFAULT_DECISION: ClientPermissionDecision = "ask";

/** The Permissions tab's Client permissions section kept in the account's
 * documents: the reads and writes the desktop's routes answer from the
 * computer's store, each answering the section's whole view. */
export function accountClientPermissionsSection(
  store: ConnectorClientPermissions,
): ComputerClientPermissions {
  const view = (workspaceId: string): UiClientPermissions => {
    const held = store.held(workspaceId);
    return {
      rows: SECTION_COPY.map((copy) => {
        const stored = held[copy.permission] ?? null;
        return {
          ...copy,
          decision: stored ?? DEFAULT_DECISION,
          source: stored === null ? "default" : "workspace",
          stored,
        };
      }),
    };
  };
  return {
    get: async (workspaceId) =>
      (await store.read()) ?? {
        ok: true,
        status: 200,
        body: view(workspaceId),
      },
    put: async (workspaceId, permission, decision) => {
      const written = await store.write(workspaceId, permission, decision);
      return written.ok
        ? { ok: true, status: 200, body: view(workspaceId) }
        : written;
    },
  };
}
