// Each workspace's address on Imbue Studio on the web, for a device whose
// network blocks the SSH it reaches the workspace over. The web reaches a
// workspace at its share address, so only a workspace with an active share
// has one -- and Imbue Cloud, which says whether it does and where the web
// is served from, answers over HTTPS on the same network that blocks the SSH.

import type { ConnectorShareStatus } from "../platform/connector/shareStatus";
import { isShareActive } from "../platform/connector/shareStatus";

/** The workspace whose web address is asked for. */
export interface WebWorkspaceLinkSubject {
  readonly agentId: string;
  /** What Imbue Cloud knows the workspace's share by; "" when unknown. */
  readonly hostId: string;
  /** The account the workspace belongs to; "" when it belongs to none. */
  readonly accountUserId: string;
}

export interface WebWorkspaceLinksOptions {
  /** Whether this client has a way to a workspace other than the web; one that does not offers no link. */
  readonly isOffered: boolean;
  /** The share status client for `accountId`, or null when that account is not signed in here. */
  readonly shareStatusFor: (accountId: string) => ConnectorShareStatus | null;
  readonly redraw: () => void;
  /** How long after an unanswered read a workspace's share is asked about again. */
  readonly retryAfterMs: number;
  /** How long Imbue Cloud's answer about a workspace's share stands before it is
   * asked again: a share can be created or destroyed while the window is up. */
  readonly refreshAfterMs: number;
  readonly now?: () => number;
}

export class WebWorkspaceLinks {
  /** The web's origin for each workspace whose share Imbue Cloud has answered for (null for one with no address on the web), and when it answered. */
  private readonly answerByHostId = new Map<
    string,
    { webOrigin: string | null; answeredAtMs: number }
  >();
  /** When each workspace whose share is being read, or could not be, may next be asked about. */
  private readonly nextAskAtMsByHostId = new Map<string, number>();
  private readonly now: () => number;

  constructor(private readonly options: WebWorkspaceLinksOptions) {
    this.now = options.now ?? (() => Date.now());
  }

  /** The workspace's address on the web, or null while its share is unknown or
   * when it has none. Asking about a workspace whose share is unknown, or whose
   * answer is older than the refresh wait, reads it from Imbue Cloud and
   * redraws once the answer lands; the held answer stands meanwhile. */
  urlFor(subject: WebWorkspaceLinkSubject): string | null {
    if (!this.options.isOffered || subject.hostId === "") return null;
    const answer = this.answerByHostId.get(subject.hostId);
    if (
      answer === undefined ||
      this.now() >= answer.answeredAtMs + this.options.refreshAfterMs
    ) {
      this.askShareStatus(subject);
    }
    if (answer === undefined || answer.webOrigin === null) return null;
    return `${answer.webOrigin}/web/workspace/${encodeURIComponent(subject.agentId)}`;
  }

  private askShareStatus(subject: WebWorkspaceLinkSubject): void {
    if (subject.accountUserId === "") return;
    const nextAskAtMs = this.nextAskAtMsByHostId.get(subject.hostId);
    if (nextAskAtMs !== undefined && this.now() < nextAskAtMs) return;
    const shareStatus = this.options.shareStatusFor(subject.accountUserId);
    if (shareStatus === null) return;
    // Held until the answer lands, so the redraws in between ask nothing.
    this.nextAskAtMsByHostId.set(subject.hostId, Number.POSITIVE_INFINITY);
    void shareStatus.get(subject.hostId).then((result) => {
      let webOrigin: string | null;
      if (result.ok) {
        const chromeOrigin = isShareActive(result.body)
          ? result.body.chrome_origin
          : null;
        webOrigin = chromeOrigin ? chromeOrigin.replace(/\/+$/, "") : null;
      } else if (result.answeredBy === "upstream" && result.status === 404) {
        // Imbue Cloud's own 404 is a workspace that was never shared.
        webOrigin = null;
      } else {
        // Unanswered on a flaky network: the held answer, if any, stands, and
        // the share is asked about again later.
        this.nextAskAtMsByHostId.set(
          subject.hostId,
          this.now() + this.options.retryAfterMs,
        );
        return;
      }
      this.answerByHostId.set(subject.hostId, {
        webOrigin,
        answeredAtMs: this.now(),
      });
      this.nextAskAtMsByHostId.delete(subject.hostId);
      this.options.redraw();
    });
  }
}
