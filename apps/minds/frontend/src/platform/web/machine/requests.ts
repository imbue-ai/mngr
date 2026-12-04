// The requests group of the machine client on the web, and what the tab
// holds of every machine's pending requests.
//
// No backend keeps a list of every workspace's requests for a page the
// connector serves. Each machine keeps its own, and the tab holds what each
// last answered: the state feed reads every machine on its poll, and every
// read a page makes of one machine's requests is kept too. `list` answers
// from what is held, so a page that lists every workspace's requests sends
// nothing, and holds none of them until the feed's first poll of the
// machines has ended (`hasReadPending`).
//
// Every request the web sees is one a machine keeps, so there is no verdict
// for the user's computer to record (`resolve`), and no feature of a computer
// to grant or deny through one (`grant`, `deny`).

import type { KeptMachineRequests, MachineRequests } from "../../machine/requests";
import { refusalCodeOf } from "../../machine/sender";
import type {
  MachineRequest,
  MachineRequestsAnswer,
  PermissionRequest,
  RecordedVerdict,
} from "../../machine/operations";
import type { ClientResult } from "../../result";
import { notOffered } from "../notOffered";

/** How many polls in a row a machine may go unread before the tab holds
 * none of its requests: what it last answered is kept for one. */
const UNREAD_POLLS_KEPT = 1;

const UNKNOWN_REQUEST_CODE = "UNKNOWN_REQUEST";
const REQUEST_RESOLVED_CODE = "REQUEST_RESOLVED";
const HTTP_NOT_FOUND = 404;

const RESOLUTION_BY_VERDICT: Readonly<Record<string, string>> = {
  GRANTED: "granted",
  DENIED: "denied",
};

/** What a workspace's record says of it, for a request's row. */
export interface RequestWorkspace {
  readonly name: string;
  readonly accent: string;
}

/** A pending request with the workspace whose machine keeps it. */
export interface HeldRequest {
  readonly workspaceId: string;
  readonly request: MachineRequest;
}

/** What the tab holds of every machine's pending requests. */
export interface PendingRequestsBook {
  /** Keep what a machine answered of its requests just now. */
  noteAnswer(workspaceId: string, answer: MachineRequestsAnswer): void;
  /** A request got its verdict: it is pending no longer, whatever the
   * machine last listed. */
  noteResolved(workspaceId: string, requestId: string): void;
  /** A poll has ended, having read `readIds`: every other machine went
   * unread once more, and holds none once that is one poll too many. */
  notePollEnded(readIds: ReadonlySet<string>): void;
  /** A poll has read the machines, and every request it found is named,
   * so the pages have been given it: what is held is what is pending. */
  noteRead(): void;
  /** Whether that has ever been so. Until it has, the tab holds no request
   * because nothing has answered yet, and not because nothing is pending. */
  hasBeenRead(): boolean;
  /** Every pending request held, newest first. */
  pending(): readonly HeldRequest[];
  /** Every machine whose answer is held, whether or not it holds a request. */
  machineIds(): readonly string[];
  /** Call `listener` each time what is held changes. Answers a function that
   * takes the listener off. */
  onChange(listener: () => void): () => void;
}

export function createPendingRequestsBook(): PendingRequestsBook {
  const held = new Map<
    string,
    { requests: readonly MachineRequest[]; unreadPollCount: number }
  >();
  // A request that got its verdict here is pending no longer, whatever a
  // read that was under way when it did goes on to answer.
  const resolvedIds = new Set<string>();
  const listeners = new Set<() => void>();
  let lastKey = "";
  let isRead = false;

  function changed(): void {
    const key = JSON.stringify(
      [...held].map(([workspaceId, entry]) => [
        workspaceId,
        entry.requests.map((request) => request.request_id),
      ]),
    );
    if (key === lastKey) return;
    lastKey = key;
    for (const listener of [...listeners]) listener();
  }

  return {
    noteAnswer(workspaceId, answer) {
      held.set(workspaceId, {
        requests: answer.pending.filter(
          (request) => !resolvedIds.has(request.request_id),
        ),
        unreadPollCount: 0,
      });
      changed();
    },
    noteResolved(workspaceId, requestId) {
      resolvedIds.add(requestId);
      const entry = held.get(workspaceId);
      if (entry === undefined) return;
      entry.requests = entry.requests.filter(
        (request) => request.request_id !== requestId,
      );
      changed();
    },
    notePollEnded(readIds) {
      for (const [workspaceId, entry] of [...held]) {
        if (readIds.has(workspaceId)) continue;
        entry.unreadPollCount += 1;
        if (entry.unreadPollCount > UNREAD_POLLS_KEPT) held.delete(workspaceId);
      }
      changed();
    },
    noteRead() {
      isRead = true;
    },
    hasBeenRead: () => isRead,
    pending() {
      return [...held]
        .flatMap(([workspaceId, entry]) =>
          entry.requests.map((request) => ({ workspaceId, request })),
        )
        .sort((left, right) =>
          right.request.created_at.localeCompare(left.request.created_at),
        );
    },
    machineIds: () => [...held.keys()],
    onChange(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
  };
}

/** A request a machine keeps, as every page reads a pending request. */
export function permissionRequestOf(
  held: HeldRequest,
  workspace: RequestWorkspace,
): PermissionRequest {
  const { request, workspaceId } = held;
  return {
    request_id: request.request_id,
    workspace_id: workspaceId,
    workspace_name: workspace.name,
    workspace_accent: workspace.accent,
    agent_id: request.agent_id,
    kind: request.kind,
    payload: request.payload,
    rationale: request.rationale,
    created_at: request.created_at,
    refusal_notice: null,
    is_kept_on_machine: true,
    devices: request.devices,
  };
}

/** The verdicts a machine has recorded, in the shape a workspace's chat
 * reads them in for its requests' cards. */
function resolutionsOf(resolved: readonly RecordedVerdict[]): {
  resolutions: { request_id: string; resolution: string }[];
} {
  return {
    resolutions: resolved
      .filter((verdict) =>
        Object.hasOwn(RESOLUTION_BY_VERDICT, verdict.verdict),
      )
      .map((verdict) => ({
        request_id: verdict.request_id,
        resolution: RESOLUTION_BY_VERDICT[verdict.verdict],
      })),
  };
}

export interface WebRequestsDeps {
  /** The operations of a machine that keeps its requests, over the signed
   * path. */
  readonly kept: KeptMachineRequests;
  readonly book: PendingRequestsBook;
  /** A workspace's name and colour, from its record. */
  readonly workspaceOf: (workspaceId: string) => RequestWorkspace;
}

export function createWebRequests(deps: WebRequestsDeps): MachineRequests {
  const { kept, book } = deps;
  // Several callers read one machine at a time, and a read that is sent
  // again after a refusal can land after one that began later. Only an
  // answer no later read has overtaken is kept.
  let startedReadCount = 0;
  const keptReadNumberOf = new Map<string, number>();

  async function listKept(
    workspaceId: string,
  ): Promise<ClientResult<MachineRequestsAnswer>> {
    startedReadCount += 1;
    const readNumber = startedReadCount;
    const answered = await kept.listKept(workspaceId);
    if (answered.ok && readNumber > (keptReadNumberOf.get(workspaceId) ?? 0)) {
      keptReadNumberOf.set(workspaceId, readNumber);
      book.noteAnswer(workspaceId, answered.body);
    }
    return answered;
  }

  /** Hold a request as answered once its machine says it has a verdict, whoever gave it. */
  function noteVerdict<Answer>(
    workspaceId: string,
    requestId: string,
    resolved: ClientResult<Answer>,
  ): ClientResult<Answer> {
    const code = refusalCodeOf(resolved);
    const hasVerdict =
      resolved.ok ||
      code === REQUEST_RESOLVED_CODE ||
      code === UNKNOWN_REQUEST_CODE;
    if (hasVerdict) book.noteResolved(workspaceId, requestId);
    return resolved;
  }

  return {
    list: () =>
      Promise.resolve({
        ok: true,
        status: 200,
        body: {
          requests: book
            .pending()
            .map((held) =>
              permissionRequestOf(held, deps.workspaceOf(held.workspaceId)),
            ),
        },
      }),

    hasReadPending: () => book.hasBeenRead(),

    async get(workspaceId, requestId) {
      const answered = await listKept(workspaceId);
      if (!answered.ok) return answered;
      const request = answered.body.pending.find(
        (each) => each.request_id === requestId,
      );
      if (request === undefined)
        return {
          ok: false,
          status: HTTP_NOT_FOUND,
          body: {
            code: UNKNOWN_REQUEST_CODE,
            error: "The machine keeps no pending request of that id.",
            detail: null,
          },
          answeredBy: "upstream",
        };
      return {
        ok: true,
        status: 200,
        body: {
          request: permissionRequestOf(
            { workspaceId, request },
            deps.workspaceOf(workspaceId),
          ),
          // The dialog of a request for a third-party service is built in
          // the front end, and one for a computer's own feature is the
          // computer's to compute.
          detail: null,
        },
      };
    },

    listKept,

    async resolveKept(workspaceId, verdict) {
      return noteVerdict(workspaceId, verdict.request_id, await kept.resolveKept(workspaceId, verdict));
    },

    async grantKeptLimited(workspaceId, grant) {
      return noteVerdict(workspaceId, grant.request_id, await kept.grantKeptLimited(workspaceId, grant));
    },

    async resolutions(workspaceId) {
      const answered = await listKept(workspaceId);
      if (!answered.ok) return answered;
      return {
        ok: true,
        status: 200,
        body: resolutionsOf(answered.body.resolved),
      };
    },

    resolve: () => Promise.resolve(notOffered()),
    grant: () => Promise.resolve(notOffered()),
    deny: () => Promise.resolve(notOffered()),
  };
}
