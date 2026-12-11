// A workspace's update actions on the web: each is the shared tracker's,
// through the workspace's own routes. A workspace whose template is from
// before it held its own update settings is changed from the desktop app.

import type { RequestResult } from "../../result";
import type { WorkspaceHeldSettings } from "../../workspace/heldSettings";
import { writeOwnAutoUpdate } from "../../workspace/ownAutoUpdate";
import { writeOwnQuietHours } from "../../workspace/ownQuietHours";
import { writeReleaseChannel } from "../../workspace/releaseChannel";
import type { WorkspaceUpdateTracker } from "../../workspace/updateTracker";
import type { WorkspaceUpdates } from "../../workspace/updates";
import { managedFromDesktop, needsDesktopUpdate } from "./routeOnly";

const OK: RequestResult = { ok: true, status: 200, body: { ok: true } };

/** `onActed` is called after every action, so that whatever keeps the update
 * rows current reads them again. */
export function createWebUpdates(
  tracker: WorkspaceUpdateTracker,
  heldSettings: WorkspaceHeldSettings,
  onActed: () => void,
): WorkspaceUpdates {
  const acted = async (
    action: Promise<RequestResult>,
  ): Promise<RequestResult> => {
    const result = await action;
    onActed();
    return result;
  };
  return {
    rows: tracker,
    gettingCurrent: tracker.gettingCurrent,
    now: (workspaceId, targetRef) =>
      acted(tracker.start(workspaceId, targetRef)),
    schedule: (workspaceId, targetRef) =>
      acted(tracker.scheduleUpdate(workspaceId, targetRef)),
    cancelSchedule: (workspaceId) => acted(tracker.cancelSchedule(workspaceId)),
    skip: (workspaceId) => acted(tracker.skip(workspaceId)),
    // The chat that asks for an AI account is opened by the desktop's
    // backend, with a program of its own in the workspace.
    signIn: () =>
      Promise.resolve(
        managedFromDesktop(
          "Open the workspace and sign it in to an AI account there, or use the Imbue Studio desktop app.",
        ),
      ),
    bulkNow: (workspaceIds) => {
      // Not waited on: each start may take minutes, and each row reports its own.
      void tracker.startEvery(workspaceIds).then(onActed);
      return Promise.resolve(OK);
    },
    bulkSchedule: (workspaceIds) => {
      void tracker.scheduleEvery(workspaceIds).then(onActed);
      return Promise.resolve(OK);
    },
    dismissOutcome: (workspaceId) => acted(tracker.dismissOutcome(workspaceId)),
    dismissNote: (workspaceId) => acted(tracker.dismissNote(workspaceId)),
    setAutoUpdate: async (workspaceId, override) => {
      const written = await writeOwnAutoUpdate(
        heldSettings,
        tracker,
        workspaceId,
        override,
      );
      if (written === "OLDER_TEMPLATE") return needsDesktopUpdate();
      if (written.ok) onActed();
      return written;
    },
    setQuietHours: async (workspaceId, hours) => {
      const written = await writeOwnQuietHours(
        heldSettings,
        tracker,
        workspaceId,
        hours,
      );
      if (written === "OLDER_TEMPLATE") return needsDesktopUpdate();
      if (written.ok) onActed();
      return written;
    },
    setReleaseChannel: async (workspaceId, channel) => {
      const written = await writeReleaseChannel(
        heldSettings,
        tracker,
        workspaceId,
        channel,
      );
      if (written === "OLDER_TEMPLATE") return needsDesktopUpdate();
      if (written.ok) onActed();
      return written;
    },
  };
}
