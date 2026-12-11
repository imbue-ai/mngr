import type { RequestResult } from "../../result";
import type { WorkspaceHeldSettings } from "../../workspace/heldSettings";
import {
  ownAutoUpdateUnwritten,
  writeOwnAutoUpdate,
} from "../../workspace/ownAutoUpdate";
import {
  ownQuietHoursUnwritten,
  writeOwnQuietHours,
} from "../../workspace/ownQuietHours";
import {
  releaseChannelUnwritten,
  writeReleaseChannel,
} from "../../workspace/releaseChannel";
import type { UpdateRun } from "../../workspace/updateRecords";
import type { WorkspaceUpdateTracker } from "../../workspace/updateTracker";
import type { WorkspaceUpdates } from "../../workspace/updates";
import { JSON_HEADERS, segment } from "../paths";
import type { DesktopTransport } from "../transport";

const OK: RequestResult = { ok: true, status: 200, body: { ok: true } };

/** Tells the backend of a run a workspace says is under way.
 *
 * The backend holds recovery back while an update applies, which it can do
 * only for a run it knows of. A run's own record is written some time after
 * its chat is created, so the backend is told of the run by its chat, and of
 * the start the workspace names for it: the run may have begun long before,
 * and the backend tells its record from an earlier run's by that. Every
 * update in the Updates chat has that chat's name, so it is told of the
 * run's recurrence too. */
export function createRunWatch(
  transport: DesktopTransport,
): (workspaceId: string, run: UpdateRun) => void {
  return (workspaceId, run) => {
    // Nobody waits on it: the backend learns of the run from the run's own
    // record all the same, only later.
    void transport
      .request(`/ui/api/updates/${segment(workspaceId)}/watch`, {
        method: "POST",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify({
          chat_agent_name: run.chat_agent_name,
          chat_agent_id: run.is_chat_gone ? "" : run.chat_id,
          run_started_at:
            run.started_at === null
              ? null
              : new Date(run.started_at * 1000).toISOString(),
          recurrence_id: run.recurrence_id,
        }),
      })
      .then((result) => {
        if (!result.ok)
          console.warn(
            `The backend could not be told of the update running in ${workspaceId} (HTTP ${result.status}), so it does not hold recovery back for it yet`,
            result.body,
          );
      });
  };
}

/** A workspace's update actions on the desktop.
 *
 * A workspace that holds its own update settings is acted on through its
 * own routes, by the shared tracker. Which workspaces those are is what the
 * backend's facts say, so that a row and the actions on it never disagree,
 * and a stopped workspace keeps the way it was last acted on. */
export function createDesktopUpdates(
  transport: DesktopTransport,
  tracker: WorkspaceUpdateTracker,
  heldSettings: WorkspaceHeldSettings,
): WorkspaceUpdates {
  // CLEANUP: every use of `post` below but `signIn` goes with the backend's
  // sweep: once every workspace holds its own update settings, each of
  // these methods is the tracker's alone.
  const post = (path: string, body: unknown) =>
    transport.request(`/ui/api/updates/${path}`, {
      method: "POST",
      credentials: "same-origin",
      headers: JSON_HEADERS,
      body: JSON.stringify(body),
    });
  const split = (workspaceIds: readonly string[]) => ({
    tracked: workspaceIds.filter((id) => tracker.tracks(id)),
    older: workspaceIds.filter((id) => !tracker.tracks(id)),
  });
  return {
    rows: tracker,
    gettingCurrent: tracker.gettingCurrent,
    now: (workspaceId, targetRef) =>
      tracker.tracks(workspaceId)
        ? tracker.start(workspaceId, targetRef)
        : post(`${segment(workspaceId)}/now`, { target_ref: targetRef }),
    schedule: (workspaceId, targetRef) =>
      tracker.tracks(workspaceId)
        ? tracker.scheduleUpdate(workspaceId, targetRef)
        : post(`${segment(workspaceId)}/schedule`, { target_ref: targetRef }),
    cancelSchedule: (workspaceId) =>
      tracker.tracks(workspaceId)
        ? tracker.cancelSchedule(workspaceId)
        : post(`${segment(workspaceId)}/schedule/cancel`, {}),
    skip: (workspaceId) =>
      tracker.tracks(workspaceId)
        ? tracker.skip(workspaceId)
        : post(`${segment(workspaceId)}/skip`, {}),
    signIn: (workspaceId) => post(`${segment(workspaceId)}/sign-in`, {}),
    bulkNow: async (workspaceIds) => {
      const { tracked, older } = split(workspaceIds);
      // A lapsed login keeps every start from its workspace and leaves no
      // row saying so, so the press itself is answered with it.
      const refusal = await tracker.loginLapsedRefusal(tracked);
      if (refusal !== null) return refusal;
      // Not waited on: each start may take minutes, and each row reports its own.
      void tracker.startEvery(tracked);
      return older.length > 0 ? post("bulk/now", { agent_ids: older }) : OK;
    },
    bulkSchedule: async (workspaceIds) => {
      const { tracked, older } = split(workspaceIds);
      const refusal = await tracker.loginLapsedRefusal(tracked);
      if (refusal !== null) return refusal;
      void tracker.scheduleEvery(tracked);
      return older.length > 0
        ? post("bulk/schedule", { agent_ids: older })
        : OK;
    },
    dismissOutcome: (workspaceId) =>
      tracker.tracks(workspaceId)
        ? tracker.dismissOutcome(workspaceId)
        : post(`${segment(workspaceId)}/dismiss`, {}),
    dismissNote: (workspaceId) =>
      tracker.tracks(workspaceId)
        ? tracker.dismissNote(workspaceId)
        : post(`${segment(workspaceId)}/note/dismiss`, {}),
    setAutoUpdate: async (workspaceId, override) => {
      if (!tracker.tracks(workspaceId))
        return post(`${segment(workspaceId)}/auto-update`, {
          mode: override?.mode ?? null,
          window_start_hour: override?.window_start_hour ?? null,
          window_end_hour: override?.window_end_hour ?? null,
        });
      const written = await writeOwnAutoUpdate(
        heldSettings,
        tracker,
        workspaceId,
        override,
      );
      // A workspace the tracker tracks holds its own update settings, so one
      // that says it serves no route for them did not take the write.
      return written === "OLDER_TEMPLATE" ? ownAutoUpdateUnwritten() : written;
    },
    setQuietHours: async (workspaceId, hours) => {
      // A workspace the tracker does not track holds no update settings:
      // its page offers no quiet hours apart from its auto-update setting.
      if (!tracker.tracks(workspaceId)) return ownQuietHoursUnwritten();
      const written = await writeOwnQuietHours(
        heldSettings,
        tracker,
        workspaceId,
        hours,
      );
      return written === "OLDER_TEMPLATE" ? ownQuietHoursUnwritten() : written;
    },
    setReleaseChannel: async (workspaceId, channel) => {
      // A workspace the tracker does not track holds no update settings: it
      // follows no channel, and its page offers none.
      if (!tracker.tracks(workspaceId)) return releaseChannelUnwritten();
      const written = await writeReleaseChannel(
        heldSettings,
        tracker,
        workspaceId,
        channel,
      );
      return written === "OLDER_TEMPLATE" ? releaseChannelUnwritten() : written;
    },
  };
}
