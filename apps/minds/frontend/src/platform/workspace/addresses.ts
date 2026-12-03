/** Where a workspace's own interface is reached. How those addresses are
 * built, and how one is read back, is the platform's: no module outside
 * src/platform writes or parses one. */
export interface WorkspaceAddresses {
  /** The address that enters the workspace: a path of the app's own origin,
   * which a page names as where to go back to. */
  entryUrl(workspaceId: string): string;
  /** The address that opens the workspace in a browser tab of its own. */
  tabUrl(workspaceId: string): string;
  /** What the workspace's frame loads: the whole desktop, or the one window
   * `soloWindowId` names edge to edge. `isSoloReopened` says the app reopened
   * that window, not the user. */
  frameUrl(
    workspaceId: string,
    soloWindowId: string | null,
    isSoloReopened: boolean,
  ): string;
  /** What the frame of a workspace shared with the account loads to show the
   * share at `link`. */
  sharedFrameUrl(link: string): string;
  /** Where the app the workspace serves under `label` is reached, or null
   * when the app has no label yet or the platform cannot say. */
  appUrl(workspaceId: string, label: string): string | null;
  /** Whether a page at `origin` may be what the frame of a workspace of the
   * user's own holds: a message from any other origin is not the frame's. */
  isFrameOrigin(origin: string): boolean;
  /** The workspace an address reaches: an entry address (as a finished
   * create or a page's return path carries one), a frame's, or one under a
   * workspace's own origin. Null for an address that is none of these. */
  workspaceIdOf(address: string): string | null;
}
