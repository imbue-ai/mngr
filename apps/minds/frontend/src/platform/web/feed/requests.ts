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

/** The frames for what the book holds, but for each request that still
 * awaits its name: one a catalog is needed to name, until the first read of
 * a catalog for it has ended. */
export interface RequestsFrames {
  readonly requests: UiRequestsMessage;
  readonly notifications: UiNotificationsMessage;
  /** Each pending request's workspace, by the request's id. */
  readonly workspaceIdByRequestId: Readonly<Record<string, string>>;
  /** Every machine whose answer the frames were made from, whether or not
   * it holds a request. */
  readonly machineIds: readonly string[];
  /** The machines among them one of whose requests awaits its name, and is
   * in no frame yet. */
  readonly machineIdsAwaitingNames: readonly string[];
}

export interface RequestsProducer {
  /** Read the requests of each of `machineIds`, and resolve to the ones that
   * answered. A machine whose last read has not ended is not read again. */
  read(machineIds: readonly string[]): Promise<ReadonlySet<string>>;
  /** Read one machine's requests with a read that begins no earlier than
   * this call: one under way may have been answered before what the caller
   * is looking for was filed, so it is waited out and the machine is read
   * once more. */
  readAnew(machineId: string): Promise<void>;
  /** A poll has ended, having been answered by `answeredIds`: every other
   * machine went unread once more. The book is told it has been read once
   * no request a poll found awaits its name any more. */
  pollEnded(answeredIds: ReadonlySet<string>): void;
  /** Read the catalog of each machine that holds a request it is needed to
   * name, once for each such request. Resolves once the reads of catalogs
   * under way at the call have ended, whoever began them: those of
   * `machineIds`, or of every machine when none is named. */
  readTitles(machineIds?: readonly string[]): Promise<void>;
  /** Call `listener` each time a read of a catalog has ended, which names
   * the requests it was read for. Answers a function that takes the listener
   * off. */
  onTitled(listener: () => void): () => void;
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
  // The requests the first read of a catalog has ended for: each is in the
  // frames from then on, under the catalog's name or for want of one.
  const settledRequestIds = new Set<string>();
  // The reads of catalogs under way, each with its machine.
  const titling = new Map<Promise<void>, string>();
  const titledListeners = new Set<() => void>();
  let hasPollEnded = false;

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

  /** Whether a request is named by what is held: one of a kind no catalog
   * names, or one whose service a catalog that was read names. */
  function isNamed(held: HeldRequest): boolean {
    if (held.request.kind !== PREDEFINED_KIND) return true;
    const catalog = catalogs.get(held.workspaceId);
    const scope = held.request.payload["scope"];
    return (
      catalog !== undefined &&
      typeof scope === "string" &&
      findScope(catalog, scope) !== null
    );
  }

  function needsCatalog(held: HeldRequest): boolean {
    return !isNamed(held) && !titledRequestIds.has(held.request.request_id);
  }

  /** Whether a request is left out of the frames for now, so that it is not
   * announced under one name and then under another. Only the first read of
   * a catalog is waited for: a machine whose catalog cannot be read would
   * otherwise keep its requests from the stores. */
  function isAwaitingName(held: HeldRequest): boolean {
    return !isNamed(held) && !settledRequestIds.has(held.request.request_id);
  }

  /** Tell the book it has been read, once a poll has read the machines and
   * the frames hold every request it found: a page that waits on the book
   * is drawn from the frames. */
  function noteReadOnceWhole(): void {
    if (hasPollEnded && !book.pending().some(isAwaitingName)) book.noteRead();
  }

  /** Read one machine's catalog for the requests it is needed to name. */
  function readCatalogFor(
    workspaceId: string,
    requestIds: readonly string[],
  ): void {
    const read: Promise<void> = deps
      .catalogOf(workspaceId)
      .catch((thrown: unknown) => {
        console.error(
          `Reading the catalog of ${workspaceId} stopped on an error`,
          thrown,
        );
        return null;
      })
      .then((catalog) => {
        if (catalog !== null) catalogs.set(workspaceId, catalog);
        // Only a catalog that was read settles what a request is called.
        else for (const id of requestIds) titledRequestIds.delete(id);
        for (const id of requestIds) settledRequestIds.add(id);
        titling.delete(read);
        noteReadOnceWhole();
        for (const listener of [...titledListeners]) listener();
      });
    titling.set(read, workspaceId);
  }

  function entryOf(held: HeldRequest): UiNotificationEntry {
    const { request, workspaceId } = held;
    const workspace = deps.workspaceOf(workspaceId);
    const { title, serviceName } = requestTitleOf(
      request,
      catalogs.get(workspaceId) ?? null,
      false,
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

    async readAnew(machineId) {
      await reading.get(machineId);
      await readOne(machineId);
    },

    pollEnded(answeredIds) {
      book.notePollEnded(answeredIds);
      hasPollEnded = true;
      noteReadOnceWhole();
    },

    onChange: (listener) => book.onChange(listener),

    onTitled(listener) {
      titledListeners.add(listener);
      return () => {
        titledListeners.delete(listener);
      };
    },

    async readTitles(machineIds) {
      const wanting = book.pending().filter(needsCatalog);
      for (const held of wanting) titledRequestIds.add(held.request.request_id);
      for (const workspaceId of new Set(
        wanting.map((held) => held.workspaceId),
      ))
        readCatalogFor(
          workspaceId,
          wanting
            .filter((held) => held.workspaceId === workspaceId)
            .map((held) => held.request.request_id),
        );
      await Promise.all(
        [...titling]
          .filter(
            ([, workspaceId]) =>
              machineIds === undefined || machineIds.includes(workspaceId),
          )
          .map(([read]) => read),
      );
    },

    frames() {
      const held = book.pending();
      const pending = held.filter((each) => !isAwaitingName(each));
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
        machineIdsAwaitingNames: [
          ...new Set(
            held.filter(isAwaitingName).map((each) => each.workspaceId),
          ),
        ],
      };
    },
  };
}
