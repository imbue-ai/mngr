import type { DoorwayStatus } from './status.js';

/** A doorway that has started. */
export interface RunningDoorway {
  /**
   * Stop accepting connections and close every listener. An agent's request
   * that is being served is given the gateway's deadline. An owner's is not:
   * its connection is ended at once.
   */
  stop(): Promise<void>;
  status(): DoorwayStatus;
  /** Where the agent listener is bound, or null when the doorway serves no agent. */
  agentListenerAddress(): { readonly host: string; readonly port: number } | null;
  /** Where the signed listener is bound, or null while it is not. */
  signedListenerAddress(): { readonly host: string; readonly port: number } | null;
}

/** The doorway of the user's computer, whose owner side is on a socket its caller named. */
export interface RunningDesktopDoorway extends RunningDoorway {
  ownerSocketPath(): string;
}
