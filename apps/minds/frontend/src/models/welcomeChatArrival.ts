// Knowing when a new workspace's welcome chat, or the AI-provider chooser, is
// really on screen, so the cover over the workspace says it is ready and lowers only then.
// Outlives the creation page, like the cover it readies: the page is gone once
// the workspace is mounted, and the answer only comes from the workspace's
// frame after that.

/** Far above a healthy create's first paint, so only a chat that is not coming waits this long. */
export const WELCOME_CHAT_WAIT_BOUND_MS = 45_000;

/** How the wait ended; the values are what the desktop client's landing route takes. */
export type WelcomeChatLanding =
  | "ON_SCREEN"
  | "PROVIDER_CHOOSER_ON_SCREEN"
  | "NO_CHAT_REPORT"
  | "TIMED_OUT";

/** What a workspace's page promised to report when it announced itself (minds:workspace-ready). */
export interface WorkspaceReporting {
  reportsChatOnScreen: boolean;
  reportsProviderChooserOnScreen: boolean;
}

interface ArrivalWait {
  readonly settle: (landing: WelcomeChatLanding | null) => void;
  timer: ReturnType<typeof setTimeout> | null;
}

export class WelcomeChatArrival {
  private wait: ArrivalWait | null = null;
  private readonly setTimer: (handler: () => void, delayMs: number) => ReturnType<typeof setTimeout>;
  private readonly clearTimer: (timer: ReturnType<typeof setTimeout>) => void;

  constructor(
    setTimer: (handler: () => void, delayMs: number) => ReturnType<typeof setTimeout> = (handler, delayMs) =>
      setTimeout(handler, delayMs),
    clearTimer: (timer: ReturnType<typeof setTimeout>) => void = (timer) => clearTimeout(timer),
  ) {
    this.setTimer = setTimer;
    this.clearTimer = clearTimer;
  }

  /**
   * Wait for a new workspace's provider chooser, or the first chat it opens, to be reported on screen. Nobody here
   * knows that chat's id, so any chat of the workspace's on screen is it. A workspace that announces it reports
   * neither ends the wait, since nothing more will come from it. Resolves with how the wait ended, or null when it
   * was cancelled or a later one took over.
   */
  begin(): Promise<WelcomeChatLanding | null> {
    return new Promise((resolve) => {
      this.cancel();
      const wait: ArrivalWait = { settle: resolve, timer: null };
      this.wait = wait;
      wait.timer = this.setTimer(() => this.finish(wait, "TIMED_OUT"), WELCOME_CHAT_WAIT_BOUND_MS);
    });
  }

  noteChatOnScreen(): void {
    if (this.wait !== null) this.finish(this.wait, "ON_SCREEN");
  }

  /**
   * The provider chooser is on screen. The user's next step is to pick a provider whichever chat is
   * behind it, so the wait ends without a chat's report.
   */
  noteProviderChooserOnScreen(): void {
    if (this.wait !== null) this.finish(this.wait, "PROVIDER_CHOOSER_ON_SCREEN");
  }

  /** The workspace's page announced itself; one that promises neither report will never send one. */
  noteWorkspaceReady(reporting: WorkspaceReporting): void {
    if (this.wait === null || reporting.reportsChatOnScreen || reporting.reportsProviderChooserOnScreen) return;
    this.finish(this.wait, "NO_CHAT_REPORT");
  }

  cancel(): void {
    if (this.wait !== null) this.finish(this.wait, null);
  }

  private finish(wait: ArrivalWait, landing: WelcomeChatLanding | null): void {
    if (this.wait !== wait) return;
    this.wait = null;
    if (wait.timer !== null) this.clearTimer(wait.timer);
    wait.settle(landing);
  }
}

/** The one wait a window can run at a time. */
export const welcomeChatArrival = new WelcomeChatArrival();
