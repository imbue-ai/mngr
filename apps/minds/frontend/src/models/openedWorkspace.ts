// What a workspace being opened asks of the shell, once per page its frame
// loads: the workspace's page saying it is up is the moment. The shell acts
// on the workspace's row in the list, and a page may be up before the list
// has that row: a platform that is served no list with its page fills it a
// few seconds later, and a workspace loaded by its own address is up by then.
// The ask is then held until the row arrives.

import type { UiWorkspaceEntry } from "../platform/feed/messages";
import { isSharedEntry } from "./sharedWithMe";
import type { SharedEntry } from "./sharedWithMe";

export interface OpenedWorkspaceActions {
  /** The row of the workspace the frame is on, or null while the list has none. */
  readonly entryOf: () => UiWorkspaceEntry | null;
  /** A workspace of the account's own was opened. */
  readonly onOwnedOpened: (entry: UiWorkspaceEntry) => void;
  /** A workspace someone else shared with the account was opened. */
  readonly onSharedOpened: (entry: SharedEntry) => void;
}

export class OpenedWorkspaceTracker {
  private isOwed = false;

  constructor(private readonly actions: OpenedWorkspaceActions) {}

  /** The page the frame holds said it is up. */
  pageReady(): void {
    this.isOwed = true;
    this.settle();
  }

  /** The list changed, and may now hold the row a page that is up waits on. */
  listChanged(): void {
    this.settle();
  }

  /** The frame left the page it held, so nothing is owed for it any more. */
  pageLeft(): void {
    this.isOwed = false;
  }

  private settle(): void {
    if (!this.isOwed) return;
    const entry = this.actions.entryOf();
    if (entry === null) return;
    this.isOwed = false;
    if (isSharedEntry(entry)) this.actions.onSharedOpened(entry);
    else this.actions.onOwnedOpened(entry);
  }
}
