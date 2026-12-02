// The pending permission requests, as the platform's feed last gave them.
//
// A pending request never opens anything on its own: it waits behind the
// in-chat card's "Review & respond" button, the Permissions tab's "Waiting
// on you" rows, and the notification feed's rows and toasts (whose display
// state lives in NotificationsStore; only the review gesture's is-it-still-
// pending check reads this set). This store is only the live set those
// surfaces (and the popup's own reconciliation) read.

import type { UiRequestsMessage } from "../platform/feed/messages";
import type { PlatformAdapter } from "../platform/adapter";
import { getPlatform } from "../platform/current";
import {
  retainWarmedRequestDetails,
  warmRequestDetail,
} from "./requestDetailPrefetch";

export class RequestsStore {
  requestIds: readonly string[] = [];
  /** The requests that left the set because their machine could not be read,
   * which says nothing of them: each stays here until its machine is read
   * again. Only a feed that reads the machines itself has any. */
  lapsedRequestIds: readonly string[] = [];
  private lapsedWorkspaceIdByRequestId: Readonly<Record<string, string>> = {};
  private workspaceAgentIds: readonly string[] = [];
  private workspaceAgentIdByRequestId: Readonly<Record<string, string>> = {};
  /** A private name, not a property: the store's own keys are the state it
   * holds, and the platform it was given is none of it. */
  readonly #platform: PlatformAdapter | null;

  /** `platform` is what each pending request is read through ahead of time.
   * A store given none still records the set, which is what every surface
   * reads. */
  constructor(platform: PlatformAdapter | null = getPlatform()) {
    this.#platform = platform;
  }

  /** Pending permissions survive clearing or opening their notification reminders. */
  hasPendingForWorkspace(workspaceAgentId: string | null): boolean {
    return (
      workspaceAgentId !== null &&
      this.workspaceAgentIds.includes(workspaceAgentId)
    );
  }

  /** The workspace a pending request belongs to, or null for one whose
   * workspace could not be named. */
  workspaceIdOf(requestId: string): string | null {
    return Object.hasOwn(this.workspaceAgentIdByRequestId, requestId)
      ? this.workspaceAgentIdByRequestId[requestId]
      : null;
  }

  /** `warmIds` are the requests whose dialog is read ahead of time: every
   * pending one unless whatever feeds the store names fewer. A feed for which
   * reading a request costs its machine a round trip of its own names the
   * ones the page is likely to open.
   *
   * `readWorkspaceIds` are the workspaces whose machines the message was
   * read from, for a feed that reads them itself; null for one that is sent
   * the set, where a request that left it has its verdict. */
  applyRequestsMessage(
    message: UiRequestsMessage,
    warmIds: readonly string[] = message.request_ids,
    readWorkspaceIds: readonly string[] | null = null,
  ): void {
    const lapsed: Record<string, string> = {};
    if (readWorkspaceIds !== null) {
      const heldBefore = { ...this.lapsedWorkspaceIdByRequestId, ...this.workspaceAgentIdByRequestId };
      for (const [id, workspaceId] of Object.entries(heldBefore))
        if (!message.request_ids.includes(id) && !readWorkspaceIds.includes(workspaceId)) lapsed[id] = workspaceId;
    }
    this.lapsedWorkspaceIdByRequestId = lapsed;
    this.lapsedRequestIds = Object.keys(lapsed);
    this.requestIds = message.request_ids;
    this.workspaceAgentIds = message.workspace_agent_ids ?? [];
    this.workspaceAgentIdByRequestId = message.workspace_agent_id_by_request_id ?? {};
    // Read what reviewing each of these will need as soon as we know they are
    // pending, rather than when one is opened, so every way in -- the in-chat
    // card's button, a "Waiting on you" row, a deep link -- opens on a request
    // that has already arrived, for as long as that read is young enough to
    // answer.
    retainWarmedRequestDetails(this.requestIds);
    if (this.#platform === null) return;
    for (const id of warmIds) {
      const workspaceId = this.workspaceIdOf(id);
      if (workspaceId !== null) warmRequestDetail(id, workspaceId, this.#platform);
    }
  }
}
