// The prototype's state feed. The stores are seeded from the scenario's
// bootstrap before the first render, and nothing changes them afterwards: a
// scenario is one frozen moment of the app.

import type { FeedHandlers, StateFeed } from "../adapter";
import type { UiSnapshot } from "../../generated/ui";

export class StaticFeed implements StateFeed {
  readonly clientId = "prototype";
  readonly isConnected: boolean;
  readonly isVisiblyReconnecting: boolean;
  private readonly snapshot: UiSnapshot;

  constructor(snapshot: UiSnapshot, isReconnecting: boolean) {
    this.snapshot = snapshot;
    this.isConnected = !isReconnecting;
    this.isVisiblyReconnecting = isReconnecting;
  }

  start(handlers: FeedHandlers): void {
    // The shell reacts to health as it arrives (the recovery card, the
    // titlebar's status), so each reading the snapshot holds is announced once.
    for (const health of this.snapshot.health) handlers.onHealthChanged?.({ ...health, is_snapshot: true });
  }

  stop(): void {}

  setClientState(): void {}

  resendClientState(): void {}

  readPendingRequestsNow(): Promise<void> {
    return Promise.resolve();
  }
}
