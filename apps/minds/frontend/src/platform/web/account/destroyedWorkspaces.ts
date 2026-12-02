// The backups Imbue Cloud keeps of destroyed workspaces, on the web: the
// list, composed from what the connector says of the account's records, its
// repositories and its retention, and the deletion of one. A backup is
// downloaded where restic runs on the user's computer, which the web is not.

import type { AccountDestroyedWorkspaces } from "../../account/destroyedWorkspaces";
import { connectorResult, createConnectorApi } from "../../connector/api";
import {
  DESTROYED_STATE,
  deleteWholeRepository,
  momentOfStamp,
} from "../../connector/backupRepositories";
import { browserSchedule } from "../../lifecycle/operation";
import type { Schedule } from "../../lifecycle/operation";
import type { Fetcher } from "../../result";

const SECONDS_PER_DAY = 86_400;
const MS_PER_DAY = SECONDS_PER_DAY * 1000;
const BYTES_PER_GB = 1024 ** 3;
const BYTES_PER_MB = 1024 ** 2;

/** How long a destroyed workspace's backup is kept when the connector does
 * not say: what it keeps them for today. */
export const RETENTION_FALLBACK_SECONDS = 30 * SECONDS_PER_DAY;

export const DOWNLOAD_ELSEWHERE_HINT =
  "Download this backup from the Imbue Studio desktop app.";

/** The retention the connector publishes. It is a route anyone may read and
 * no operation of the client API, so it is read as the connector's version
 * is: by a plain request, whose answer is taken leniently. */
async function retentionSeconds(fetcher: Fetcher): Promise<number> {
  try {
    const response = await fetcher("/policies/destroyed-workspace-backups");
    if (!response.ok) return RETENTION_FALLBACK_SECONDS;
    const answer = (await response.json()) as { retention_seconds?: unknown };
    return typeof answer.retention_seconds === "number" &&
      answer.retention_seconds > 0
      ? answer.retention_seconds
      : RETENTION_FALLBACK_SECONDS;
  } catch {
    return RETENTION_FALLBACK_SECONDS;
  }
}

function sizeDisplay(byteCount: number): string {
  return byteCount >= BYTES_PER_GB
    ? `${(byteCount / BYTES_PER_GB).toFixed(1)} GB`
    : `${Math.max(1, Math.round(byteCount / BYTES_PER_MB))} MB`;
}

function daysLeftDisplay(
  destroyedAt: number,
  retention: number,
  now: number,
): string {
  if (Number.isNaN(destroyedAt)) return "";
  const daysLeft = Math.round(
    (retention * 1000 - (now - destroyedAt)) / MS_PER_DAY,
  );
  return daysLeft <= 0 ? "deleting soon" : `${daysLeft} day(s) until deletion`;
}

/** `now` is the clock the days left are counted on, and `schedule` how a
 * deletion waits between two of its requests. */
export function createWebDestroyedWorkspaces(
  fetcher: Fetcher,
  now: () => number = Date.now,
  schedule: Schedule = browserSchedule,
): AccountDestroyedWorkspaces {
  const api = createConnectorApi(fetcher);
  return {
    list: async () => {
      const [listed, repositories, retention] = await Promise.all([
        connectorResult(api.GET("/sync/records")),
        connectorResult(api.GET("/backups/repositories")),
        retentionSeconds(fetcher),
      ]);
      if (!listed.ok) return listed;
      if (!repositories.ok) return repositories;
      const bytesByWorkspaceId = new Map(
        repositories.body.map((repository) => [
          repository.workspace_id,
          repository.used_bytes,
        ]),
      );
      const at = now();
      // A row is a destroyed workspace whose backup is still kept, newest
      // destroyed first, as the desktop orders its own.
      const rows = listed.body.records
        .flatMap((record) => {
          const usedBytes = bytesByWorkspaceId.get(record.agent_id);
          if (record.state !== DESTROYED_STATE || usedBytes === undefined)
            return [];
          const destroyedAt = momentOfStamp(record.destroyed_at ?? "");
          return [
            {
              destroyedAt,
              row: {
                agent_id: record.agent_id,
                display_name: record.display_name || record.agent_id,
                is_orphan: false,
                account_label: "",
                destroyed_at_display: Number.isNaN(destroyedAt)
                  ? ""
                  : new Date(destroyedAt).toISOString().slice(0, 10),
                days_left_display: daysLeftDisplay(destroyedAt, retention, at),
                has_backup: true,
                can_download: false,
                is_locked: false,
                can_delete: true,
                delete_hint: "",
                size_display: sizeDisplay(usedBytes),
                download_hint: DOWNLOAD_ELSEWHERE_HINT,
              },
            },
          ];
        })
        .sort(
          (left, right) =>
            (Number.isNaN(right.destroyedAt) ? 0 : right.destroyedAt) -
            (Number.isNaN(left.destroyedAt) ? 0 : left.destroyedAt),
        )
        .map((entry) => entry.row);
      return {
        ok: true,
        status: 200,
        body: {
          retention_days: Math.max(1, Math.round(retention / SECONDS_PER_DAY)),
          rows,
        },
      };
    },
    // A failure ends the deletion and is told on the row, whose Try again
    // sends the delete again.
    deleteBackup: (workspaceId) =>
      deleteWholeRepository(api, workspaceId, schedule, () => false),
  };
}
