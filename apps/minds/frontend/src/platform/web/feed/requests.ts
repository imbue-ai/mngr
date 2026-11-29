// The web feed's producer of pending permission requests. Nothing pushes a
// request to a page the connector serves, so the feed reads each machine's
// own list on its poll, and derives the two frames the desktop's socket
// delivers: the pending set for the requests store, and one notification for
// each pending request.
//
// What the machines answered is held in a book the web's machine client
// shares (`web/machine/requests.ts`), so a read a page makes of one machine
// reaches the stores too.

import { requestTitleOf } from "../../../machine/permissionsView";
import { findScope } from "../../../machine/catalogReading";
import type {
  UiNotificationEntry,
  UiNotificationsMessage,
  UiRequestsMessage,
} from "../../feed/messages";
import type { MachineCatalog } from "../../machine/operations";
import type {
  HeldRequest,
  PendingRequestsBook,
  RequestWorkspace,
} from "../machine/requests";

const PREDEFINED_KIND = "predefined";

export interface RequestsProducerDeps {
  readonly book: PendingRequestsBook;
  /** Read one machine's requests, which keeps what it answers in the book,
   * and say whether it answered. A machine whose doorway does not name the
   * operation is one that did not. */
  readonly read: (workspaceId: string) => Promise<boolean>;
  /** A workspace's name and colour, from its record. */
  readonly workspaceOf: (workspaceId: string) => RequestWorkspace;
  /** A machine's catalog, which names the service a request is for; null
   * when it could not be read. */
  readonly catalogOf: (workspaceId: string) => Promise<MachineCatalog | null>;
}

/** The frames for what the book holds. */
export interface RequestsFrames {
  readonly requests: UiRequestsMessage;
  readonly notifications: UiNotificationsMessage;
  /** Each pending request's workspace, by the request's id. */
  readonly workspaceIdByRequestId: Readonly<Record<string, string>>;
  /** Every machine whose answer the frames were made from, whether or not
   * it holds a request. */
  readonly machineIds: readonly string[];
}

export interface RequestsProducer {
  /** Read the requests of each of `machineIds`, and resolve to the ones that
   * answered. A machine whose last read has not ended is not read again. */
  read(machineIds: readonly string[]): Promise<ReadonlySet<string>>;
  /** A poll has ended, having been answered by `answeredIds`: every other
   * machine went unread once more. */
  pollEnded(answeredIds: ReadonlySet<string>): void;
  /** Whether every pending request is named as it will be: no catalog is
   * wanted for one, and none is being read. */
  isTitled(): boolean;
  /** Read the catalog of each machine that holds a request it is needed to
   * name, once for each such request. Resolves once every read of a catalog
   * that is under way has ended, whoever began it. */
  readTitles(): Promise<void>;
  frames(): RequestsFrames;
  /** Call `listener` each time the pending requests held change. Answers a
   * function that takes the listener off. */
  onChange(listener: () => void): () => void;
}

export function createRequestsProducer(
  deps: RequestsProducerDeps,
): RequestsProducer {
  const { book } = deps;
  const reading = new Map<string, Promise<boolean>>();
  const catalogs = new Map<string, MachineCatalog>();
  // The requests a catalog has been read for, so that one for a scope no
  // catalog names costs its machine one read and not one for every poll.
  const titledRequestIds = new Set<string>();
  // The reads of catalogs under way, which every caller waits on together.
  let titling: Promise<void> | null = null;

  function readOne(workspaceId: string): Promise<boolean> {
    const underWay = reading.get(workspaceId);
    if (underWay !== undefined) return underWay;
    const started = deps
      .read(workspaceId)
      .catch((thrown: unknown) => {
        console.error(
          `Reading the requests of ${workspaceId} stopped on an error`,
          thrown,
        );
        return false;
      })
      .finally(() => {
        reading.delete(workspaceId);
      });
    reading.set(workspaceId, started);
    return started;
  }

  /** Resolves once no catalog is being read: a read begun while this one
   * waited is waited on too. */
  function titlesRead(): Promise<void> {
    const underWay = titling;
    return underWay === null ? Promise.resolve() : underWay.then(titlesRead);
  }

  function needsCatalog(held: HeldRequest): boolean {
    if (held.request.kind !== PREDEFINED_KIND) return false;
    if (titledRequestIds.has(held.request.request_id)) return false;
    const catalog = catalogs.get(held.workspaceId);
    const scope = held.request.payload["scope"];
    return (
      catalog === undefined ||
      typeof scope !== "string" ||
      findScope(catalog, scope) === null
    );
  }

  function entryOf(held: HeldRequest): UiNotificationEntry {
    const { request, workspaceId } = held;
    const workspace = deps.workspaceOf(workspaceId);
    const { title, serviceName } = requestTitleOf(
      request,
      catalogs.get(workspaceId) ?? null,
    );
    return {
      id: request.request_id,
      kind: "permission_request",
      created_at: request.created_at,
      is_resolved: false,
      outcome: null,
      title,
      body: request.rationale,
      request_id: request.request_id,
      chat_agent_id: "",
      workspace_agent_id: workspaceId,
      workspace_name: workspace.name,
      workspace_accent: workspace.accent,
      service_name: serviceName,
    };
  }

  return {
    async read(machineIds) {
      const answered = await Promise.all(
        machineIds.map(async (workspaceId): Promise<[string, boolean]> => [
          workspaceId,
          await readOne(workspaceId),
        ]),
      );
      return new Set(
        answered.filter(([, isAnswered]) => isAnswered).map(([id]) => id),
      );
    },

    pollEnded: (answeredIds) => book.notePollEnded(answeredIds),

    onChange: (listener) => book.onChange(listener),

    isTitled: () => titling === null && !book.pending().some(needsCatalog),

    readTitles() {
      const wanting = book.pending().filter(needsCatalog);
      if (wanting.length === 0) return titlesRead();
      for (const held of wanting) titledRequestIds.add(held.request.request_id);
      const workspaceIds = [
        ...new Set(wanting.map((held) => held.workspaceId)),
      ];
      const before = titling ?? Promise.resolve();
      const started: Promise<void> = Promise.all([
        before,
        ...workspaceIds.map(async (workspaceId) => {
          const catalog = await deps
            .catalogOf(workspaceId)
            .catch((thrown: unknown) => {
              console.error(
                `Reading the catalog of ${workspaceId} stopped on an error`,
                thrown,
              );
              return null;
            });
          if (catalog !== null) {
            catalogs.set(workspaceId, catalog);
            return;
          }
          // Only a catalog that was read settles what a request is called.
          for (const held of wanting)
            if (held.workspaceId === workspaceId)
              titledRequestIds.delete(held.request.request_id);
        }),
      ]).then(() => {
        if (titling === started) titling = null;
      });
      titling = started;
      return titlesRead();
    },

    frames() {
      const pending = book.pending();
      const workspaceIdByRequestId = Object.fromEntries(
        pending.map((held) => [held.request.request_id, held.workspaceId]),
      );
      return {
        requests: {
          type: "requests",
          count: pending.length,
          request_ids: pending.map((held) => held.request.request_id),
          workspace_agent_ids: [
            ...new Set(pending.map((held) => held.workspaceId)),
          ],
          workspace_agent_id_by_request_id: workspaceIdByRequestId,
        },
        notifications: {
          type: "notifications",
          entries: pending.map(entryOf),
          unresolved_count: pending.length,
        },
        workspaceIdByRequestId,
        machineIds: book.machineIds(),
      };
    },
  };
}
