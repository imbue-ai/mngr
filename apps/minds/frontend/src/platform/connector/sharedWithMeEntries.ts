// What an account keeps about the shares that name it: the verdict of each
// share's last open, and the links the user pasted by hand. They are the
// account's documents of kind `shared_with_me` at the connector, one for each
// entry, so they follow the account to every browser and every desktop.
//
// A document's metadata is the entry itself, in plain text, under the names
// the desktop's backend reads it by (shared_with_me_store.py). The document
// has no encrypted part, so nothing here needs the account's data key.
//
// A write is built on the document as stored, and built again on the
// document the connector answers when it refuses one because the document
// moved.

import type { components } from "../../generated/connector";
import type { SharedVerdict } from "../../models/sharedWithMe";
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

export type SharedEntryKind = "listed" | "manual";

/** One entry, under the names its document's metadata gives the fields. */
export interface SharedWithMeEntry {
  /** A listed share's entry, or a pasted link's. */
  kind: SharedEntryKind;
  link: string;
  last_verdict: SharedVerdict | null;
  /** When the verdict was recorded (UTC, ISO 8601). */
  last_verdict_at: string | null;
  /** What a pasted link is called; "" for a listed share. */
  label: string;
}

export type EntriesByKey = Readonly<Record<string, SharedWithMeEntry>>;

/** What a write does to the entry under its key, given the entry as stored
 * (null: there is none). */
export type EntryChange = { put: SharedWithMeEntry } | "REMOVE" | "LEAVE";

type Failure = { ok: false } & RequestOutcome;

export interface SharedWithMeEntries {
  /** Every entry of the account by its key (a listed share's key, or a
   * pasted link's id), as the connector was last read. */
  held(): EntriesByKey;
  /** Whether the connector has answered the entries at all. */
  isRead(): boolean;
  /** Read the entries again when the last read is older than `maxAgeMs`, or
   * there was none. A failure leaves what is held as it was. */
  read(maxAgeMs?: number): Promise<Failure | null>;
  /** Change the entry under `key`. `change` is asked again for each stored
   * document the write has to be built on. Answers whether anything was
   * written. */
  write(
    key: string,
    change: (stored: SharedWithMeEntry | null) => EntryChange,
  ): Promise<ClientResult<{ isWritten: boolean }>>;
}

export const SHARED_WITH_ME_KIND = "shared_with_me";
const ACTIVE_STATE = "active";
const DELETED_STATE = "deleted";
/** The newest format of an account document this build writes. One stored
 * above it was written by a newer client: it is read, and never written. */
const SUPPORTED_DOCUMENT_FORMAT = 1;

const HTTP_CONFLICT = 409;
const REVISION_CONFLICT_CODE = "revision_conflict";
const DOCUMENT_FORMAT_TOO_NEW_CODE = "document_format_too_new";

const ENTRY_KINDS: readonly string[] = ["listed", "manual"];
const VERDICTS: readonly string[] = [
  "admitted",
  "refused",
  "misconfigured",
  "offline",
  "sign_in_failed",
];

// How many characters of a link's digest name it.
const MANUAL_LINK_ID_LENGTH = 40;

/** The entry a document's metadata holds, or null when it is not one. A key
 * the metadata lacks reads as the desktop's backend reads it: a listed
 * share's entry with no link, no verdict and no label. */
export function entryOfMetadata(
  metadata: JsonObject | null | undefined,
): SharedWithMeEntry | null {
  const stored = metadata ?? {};
  const orWhenAbsent = (name: string, absent: string): unknown =>
    stored[name] === undefined ? absent : stored[name];
  const kind = orWhenAbsent("kind", "listed");
  const link = orWhenAbsent("link", "");
  const label = orWhenAbsent("label", "");
  // An empty verdict or time is none, as the backend reads it.
  const verdict = stored["last_verdict"] || null;
  const verdictAt = stored["last_verdict_at"] || null;
  if (
    typeof kind !== "string" ||
    !ENTRY_KINDS.includes(kind) ||
    typeof link !== "string" ||
    typeof label !== "string" ||
    (verdict !== null &&
      (typeof verdict !== "string" || !VERDICTS.includes(verdict))) ||
    (verdictAt !== null &&
      (typeof verdictAt !== "string" || Number.isNaN(Date.parse(verdictAt))))
  )
    return null;
  return {
    kind: kind as SharedEntryKind,
    link,
    last_verdict: verdict as SharedVerdict | null,
    last_verdict_at: verdictAt,
    label,
  };
}

function isDocument(raw: unknown): raw is AccountDocument {
  if (typeof raw !== "object" || raw === null) return false;
  const document = raw as Record<string, unknown>;
  return (
    typeof document.doc_id === "string" &&
    typeof document.revision === "number" &&
    typeof document.state === "string"
  );
}

function entryOfDocument(
  document: AccountDocument | null,
): SharedWithMeEntry | null {
  return document === null || document.state !== ACTIVE_STATE
    ? null
    : entryOfMetadata(document.metadata);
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
    "This shared-workspace entry was written by a newer version of Imbue Studio and can only be changed there.",
    "too_new",
  );
}

/** A write the connector did not take, in the shape the pages read a refusal
 * in. A request nothing answered stays as it is, which the pages word. */
function notSaved(outcome: RequestOutcome): Failure {
  if (outcome.status === 0) return { ok: false, ...outcome };
  const said = connectorFailureOf(outcome);
  return refusal(
    outcome.status,
    `Could not save the change to what is shared with you: ${said.message || `HTTP ${outcome.status}`}`,
    said.code,
    outcome.answeredBy,
  );
}

/** The entries of the account `fetcher` reaches the connector as. */
export function createSharedWithMeEntries(
  fetcher: Fetcher,
  now: () => number = () => Date.now(),
): SharedWithMeEntries {
  const api = createConnectorApi(fetcher);
  // Every document the connector answered, the deleted ones included: a
  // write over one of those is built on its revision.
  let documents = new Map<string, AccountDocument>();
  let readAtMs: number | null = null;
  // How often a write changed what is held: with the document the connector
  // took, or with the stored one it refused the write for.
  let changeCount = 0;
  // Reads are numbered as they are sent, so that the answer of one sent
  // before the read whose answer is held is known to be the older.
  let readsSent = 0;
  let heldReadNumber = 0;

  function held(): EntriesByKey {
    const entries: Record<string, SharedWithMeEntry> = {};
    for (const [key, document] of documents) {
      if (document.state !== ACTIVE_STATE) continue;
      const entry = entryOfMetadata(document.metadata);
      if (entry !== null) entries[key] = entry;
    }
    return entries;
  }

  async function readNow(): Promise<Failure | null> {
    const changesBefore = changeCount;
    readsSent += 1;
    const readNumber = readsSent;
    const listed = await connectorResult(
      api.GET("/sync/documents/{kind}", {
        params: { path: { kind: SHARED_WITH_ME_KIND } },
      }),
    );
    if (!listed.ok) return listed;
    const answer: { documents?: unknown } | null | undefined = listed.body;
    if (!Array.isArray(answer?.documents))
      return refusal(
        502,
        "Imbue Cloud answered what you keep about your shares in a form this page cannot read.",
        null,
        "upstream",
      );
    if (readNumber < heldReadNumber) return null;
    heldReadNumber = readNumber;
    const read = new Map<string, AccountDocument>();
    for (const raw of answer.documents) {
      if (!isDocument(raw)) continue;
      read.set(raw.doc_id, raw);
      if (raw.state === ACTIVE_STATE && entryOfMetadata(raw.metadata) === null)
        console.warn(
          `[shared-with-me] skipping the unreadable entry ${raw.doc_id}`,
        );
    }
    // What a write learned while the read was out is newer than its answer.
    if (changeCount !== changesBefore)
      for (const [key, document] of documents) {
        const answered = read.get(key);
        if (answered === undefined || answered.revision < document.revision)
          read.set(key, document);
      }
    documents = read;
    readAtMs = now();
    return null;
  }

  return {
    held,
    isRead: () => readAtMs !== null,

    read: async (maxAgeMs = 0) =>
      readAtMs !== null && now() - readAtMs < maxAgeMs ? null : readNow(),

    write: async (key, change) => {
      if (readAtMs === null) {
        const failure = await readNow();
        if (failure !== null) return notSaved(failure);
      }
      return writeRebuildingOnRefusal<
        AccountDocument | null,
        ClientResult<{ isWritten: boolean }>
      >(
        documents.get(key) ?? null,
        async (current) => {
          if ((current?.document_format ?? 0) > SUPPORTED_DOCUMENT_FORMAT)
            return ended(writtenByNewerClient());
          const stored = entryOfDocument(current);
          const changed = change(stored);
          if (changed === "LEAVE" || (changed === "REMOVE" && current === null))
            return ended({ ok: true, status: 200, body: { isWritten: false } });
          const isLive = current !== null && current.state === ACTIVE_STATE;
          if (changed === "REMOVE" && !isLive)
            return ended({ ok: true, status: 200, body: { isWritten: false } });
          // A key of the stored metadata this build does not know is another
          // client's, and stays.
          const kept = isLive ? (current?.metadata ?? {}) : {};
          const stamp = new Date(now()).toISOString();
          const written = await connectorResult(
            api.PUT("/sync/documents/{kind}/{doc_id}", {
              params: { path: { kind: SHARED_WITH_ME_KIND, doc_id: key } },
              // The stamps are the connector's own; it ignores what a request
              // sends for them.
              body: {
                kind: SHARED_WITH_ME_KIND,
                doc_id: key,
                document_format: SUPPORTED_DOCUMENT_FORMAT,
                revision: (current?.revision ?? 0) + 1,
                state: changed === "REMOVE" ? DELETED_STATE : ACTIVE_STATE,
                metadata:
                  changed === "REMOVE" ? kept : { ...kept, ...changed.put },
                created_at: current?.created_at ?? stamp,
                updated_at: stamp,
              },
            }),
          );
          if (written.ok) {
            changeCount += 1;
            documents.set(key, written.body);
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
          // The connector holds no document: the one this write was built on
          // was purged, and the write is a first one.
          if (!isDocument(answered) && current === null)
            return ended(notSaved(written));
          const storedNow = isDocument(answered) ? answered : null;
          changeCount += 1;
          if (storedNow === null) documents.delete(key);
          else documents.set(key, storedNow);
          return moved(storedNow);
        },
        () =>
          refusal(
            HTTP_CONFLICT,
            "What you keep about your shares kept changing while it was saved; the change was not saved. Try again.",
            "conflict",
          ),
      );
    },
  };
}

/** A pasted link as an https origin with a trailing slash, or null when it
 * is not one. */
export function normalizeManualLink(raw: string): string | null {
  const candidate = raw.trim();
  // An address that carries a user or a password is refused whole.
  if (!/^https:\/\//i.test(candidate) || /^https:\/\/[^/?#]*@/i.test(candidate))
    return null;
  let url: URL;
  try {
    url = new URL(candidate);
  } catch {
    return null;
  }
  // A share's origin is a name under a workspace domain, never an IPv6
  // literal, whose host is the only kind that holds a colon.
  if (url.hostname === "" || url.hostname.includes(":")) return null;
  const port = url.port === "" ? "" : `:${url.port}`;
  return `https://${url.hostname}${port}/`;
}

/** The key of a pasted link: the start of the link's SHA-256 in hex. A link
 * cannot be a key itself: the key is a document's id and travels in a page's
 * route, which admits hex alone. */
export async function manualLinkId(link: string): Promise<string> {
  const digest = new Uint8Array(
    await crypto.subtle.digest("SHA-256", new TextEncoder().encode(link)),
  );
  return Array.from(digest, (byte) => byte.toString(16).padStart(2, "0"))
    .join("")
    .slice(0, MANUAL_LINK_ID_LENGTH);
}
