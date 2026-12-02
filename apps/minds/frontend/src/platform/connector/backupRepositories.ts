import type { components } from "../../generated/connector";
import { browserSchedule } from "../lifecycle/operation";
import type { Schedule } from "../lifecycle/operation";
import type { ClientResult, RequestOutcome, RequestResult } from "../result";
import { connectorResult } from "./api";
import type { ConnectorApi } from "./api";
import { connectorFailureOf } from "./failure";

export type BackupRepositoryCredentials =
  components["schemas"]["RepositoryCredentials"];

/** What freeing room for a backup came to. */
export interface BackupRoomFreed {
  /** Whether a destroyed workspace's backup was deleted. */
  readonly is_freed: boolean;
}

/** The repositories Imbue Cloud keeps an account's backups in, one to a
 * workspace. */
export interface ConnectorBackupRepositories {
  /** Create the workspace's repository and answer its credentials. A
   * repository that exists is given a new token, and the one before stops
   * working. */
  create(
    workspaceId: string,
  ): Promise<ClientResult<BackupRepositoryCredentials>>;
  /** Delete the backup of the account's oldest destroyed workspace, which
   * the account would lose at the end of its retention anyway: room for a
   * backup of a workspace that is in use. A workspace among `leftAlone` is
   * passed over for the next oldest: its backup is being read. Answers once
   * that backup is gone, `is_freed: false` when no such backup is left, and a
   * failure when the connector refused the deletion or it did not finish. */
  freeRoom(
    leftAlone: ReadonlySet<string>,
  ): Promise<ClientResult<BackupRoomFreed>>;
}

/** The state of a record whose workspace was destroyed. */
export const DESTROYED_STATE = "destroyed";

const HTTP_ACCEPTED = 202;
const HTTP_SERVER_ERROR = 500;

/** How many times one deletion of a repository sends its delete, and how long
 * it waits between two of them: what the desktop's backend allows the same
 * deletion. */
export const REPOSITORY_DELETE_MAX_CALLS = 500;
export const REPOSITORY_DELETE_WAIT_MS = 500;

/** A deletion the connector had not finished after every call allowed it,
 * in the shape of a failure of the connector's own. */
const DELETE_UNFINISHED: ClientResult<never> = {
  ok: false,
  status: 504,
  body: {
    detail: {
      code: "repository_delete_unfinished",
      message: `A destroyed workspace's backup was still being deleted after ${REPOSITORY_DELETE_MAX_CALLS} requests.`,
    },
  },
  answeredBy: "upstream",
};

/** The moment a record's stamp names, in milliseconds; NaN for one that
 * names none. The connector writes a stamp as its database value prints: a
 * space between the date and the time, and microseconds, which `Date.parse`
 * is not held to read. It is put in the form every engine reads, and one
 * with no offset is UTC, as the desktop's backend reads it. */
export function momentOfStamp(stamp: string): number {
  const iso = stamp
    .trim()
    .replace(" ", "T")
    .replace(/(\.\d{3})\d+/, "$1");
  const isOffsetNamed = /(?:Z|[+-]\d{2}:\d{2})$/.test(iso);
  return Date.parse(iso.includes("T") && !isOffsetNamed ? `${iso}Z` : iso);
}

/** Delete a workspace's repository to its last object. One call deletes a
 * bounded number of objects and answers 202 while more remain, so the delete
 * is sent until the connector answers that nothing is left. Answers that
 * answer, the failure that ended the deletion, or a failure of its own once
 * `REPOSITORY_DELETE_MAX_CALLS` deletes were sent. `schedule` is how it waits
 * between two of them, and `isSentAgainAfter` names the failures after which
 * the delete is sent again like after a 202. */
export async function deleteWholeRepository(
  api: ConnectorApi,
  workspaceId: string,
  schedule: Schedule,
  isSentAgainAfter: (failure: RequestOutcome) => boolean,
): Promise<RequestResult> {
  for (let calls = 0; calls < REPOSITORY_DELETE_MAX_CALLS; calls += 1) {
    if (calls > 0)
      await new Promise<void>((resolve) =>
        schedule(resolve, REPOSITORY_DELETE_WAIT_MS),
      );
    const deleted = await connectorResult(
      api.DELETE("/backups/repositories/{workspace_id}", {
        params: { path: { workspace_id: workspaceId } },
      }),
    );
    if (!deleted.ok) {
      if (isSentAgainAfter(deleted)) continue;
      return deleted;
    }
    if (deleted.status !== HTTP_ACCEPTED) return deleted;
  }
  return DELETE_UNFINISHED;
}

/** `schedule` is how `freeRoom` waits between two requests of one deletion. */
export function createBackupRepositories(
  api: ConnectorApi,
  schedule: Schedule = browserSchedule,
): ConnectorBackupRepositories {
  return {
    create: (workspaceId) =>
      connectorResult(
        api.POST("/backups/repositories", {
          body: { workspace_id: workspaceId },
        }),
      ),
    freeRoom: async (leftAlone) => {
      const [repositories, listed] = await Promise.all([
        connectorResult(api.GET("/backups/repositories")),
        connectorResult(api.GET("/sync/records")),
      ]);
      if (!repositories.ok) return repositories;
      if (!listed.ok) return listed;
      const kept = new Set(
        repositories.body.map((repository) => repository.workspace_id),
      );
      // The connector refuses to delete the repository of a workspace whose
      // record is active, so only a destroyed one's is a candidate. One whose
      // record does not say when it was destroyed is not one either, as it is
      // not for the desktop's backend (`collect_destroyed_candidates`).
      const oldest = listed.body.records
        .flatMap((record) => {
          const destroyedAt = momentOfStamp(record.destroyed_at ?? "");
          return record.state === DESTROYED_STATE &&
            kept.has(record.agent_id) &&
            !leftAlone.has(record.agent_id) &&
            !Number.isNaN(destroyedAt)
            ? [{ agentId: record.agent_id, destroyedAt }]
            : [];
        })
        .sort((left, right) => left.destroyedAt - right.destroyedAt)[0];
      if (oldest === undefined)
        return { ok: true, status: 200, body: { is_freed: false } };
      // The room is the plan's again only once every object is gone. The
      // listing hides a repository that is being deleted, so a freeing that
      // stopped short would go on to the next workspace's backup: a request
      // nothing answered, or one the server failed, is sent again like one
      // that answered 202, and only a refusal ends the freeing.
      const deleted = await deleteWholeRepository(
        api,
        oldest.agentId,
        schedule,
        (failure) =>
          failure.status === 0 || failure.status >= HTTP_SERVER_ERROR,
      );
      return deleted.ok
        ? { ok: true, status: 200, body: { is_freed: true } }
        : deleted;
    },
  };
}

const QUOTA_EXCEEDED_CODE = "quota_exceeded";

/** Whether a failed create is the connector saying the account's plan has no
 * room for another repository, or for more stored bytes. */
export function isBackupRoomRefusal(outcome: RequestOutcome): boolean {
  return (
    outcome.answeredBy === "upstream" &&
    connectorFailureOf(outcome).code === QUOTA_EXCEEDED_CODE
  );
}
