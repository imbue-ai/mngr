import type { UiWorkspaceAutoUpdateOverride } from "../feed/messages";
import type { RequestResult } from "../result";
import type { ReleaseChannelName } from "./releaseChannel";
import type { GettingCurrent } from "./routes";
import type { WorkspaceUpdateRows } from "./updateTracker";

/** Bringing a workspace up to the version its release channel is on. */
export interface WorkspaceUpdates {
  /** Every workspace's update row, composed from what its own routes and
   * the platform's own source say of it. */
  readonly rows: WorkspaceUpdateRows;
  /** How this platform's client gets current, which the row of a workspace
   * that is too new for it is explained with. */
  readonly gettingCurrent: GettingCurrent;
  /** Start an update now. `targetRef` names an exact version, branch or
   * ref; "" is the version the workspace's release channel is on, or, for a
   * workspace whose row the platform's own source hands over, the newest
   * release that source supports. */
  now(workspaceId: string, targetRef: string): Promise<RequestResult>;
  /** Arm an update for the next quiet hours; `targetRef` as for `now`. */
  schedule(workspaceId: string, targetRef: string): Promise<RequestResult>;
  cancelSchedule(workspaceId: string): Promise<RequestResult>;
  /** Leave the workspace on its version until a newer release. */
  skip(workspaceId: string): Promise<RequestResult>;
  /** Open a chat in the workspace that asks for the AI account an update needs. */
  signIn(workspaceId: string): Promise<RequestResult>;
  /** Start an update of every workspace listed. */
  bulkNow(workspaceIds: readonly string[]): Promise<RequestResult>;
  /** Arm an update of every workspace listed for the next quiet hours. */
  bulkSchedule(workspaceIds: readonly string[]): Promise<RequestResult>;
  /** Put away how the workspace's last update ended, or why it never started. */
  dismissOutcome(workspaceId: string): Promise<RequestResult>;
  /** Put away the note that the workspace was updated. */
  dismissNote(workspaceId: string): Promise<RequestResult>;
  /** Give the workspace its own auto-update setting, or put it back on the
   * account's with null. Its own quiet hours are left as they are; the
   * override's window is kept only by a workspace whose template is from
   * before it held its own update settings, which has no quiet hours apart
   * from it. */
  setAutoUpdate(
    workspaceId: string,
    override: UiWorkspaceAutoUpdateOverride | null,
  ): Promise<RequestResult>;
  /** Give the workspace quiet hours [start, end) of its own, or put it back
   * on its account's with null. Its auto-update setting is left as it is. */
  setQuietHours(
    workspaceId: string,
    hours: readonly [number, number] | null,
  ): Promise<RequestResult>;
  /** Move the workspace to another release channel. It stays on its version
   * until that channel is on a newer one. */
  setReleaseChannel(
    workspaceId: string,
    channel: ReleaseChannelName,
  ): Promise<RequestResult>;
}
