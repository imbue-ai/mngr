// What stands between the page and its account, as the gate page shows it.
// The model asks the adapter and never the platform: one whose pages are
// served with their accounts open answers that nothing stands in the way, and
// the gate is then never drawn.

import m from "mithril";
import type { PlatformAdapter } from "../platform/adapter";
import type {
  AccountAccess,
  BlockingDesktop,
} from "../platform/account/access";
import { getPlatform } from "../platform/current";

export type AccountGateState =
  { readonly kind: "LOADING" } | Exclude<AccountAccess, { kind: "OPEN" }>;

/** How long the account's read is waited for with nothing drawn. */
export const GATE_LOADING_DELAY_MS = 200;

/** The day the account was last used from a desktop, as "December 3". */
export function desktopUsedDay(desktop: BlockingDesktop): string {
  return new Date(desktop.lastSeenAt).toLocaleDateString("en-US", {
    month: "long",
    day: "numeric",
  });
}

/** "Imbue Studio 0.10.8 on December 3": the desktop and the day. */
export function desktopUsedPhrase(desktop: BlockingDesktop): string {
  return `Imbue Studio ${desktop.version} on ${desktopUsedDay(desktop)}`;
}

export class AccountGateModel {
  state: AccountGateState = { kind: "LOADING" };
  password = "";
  isRemembered = false;
  isBusy = false;
  error = "";

  private readonly platform: PlatformAdapter;
  private readonly redraw: () => void;
  private opened: ((accountId: string | null) => void) | null = null;
  private isReading = false;

  constructor(
    platform: PlatformAdapter = getPlatform(),
    redraw: () => void = m.redraw,
  ) {
    this.platform = platform;
    this.redraw = redraw;
  }

  /** Resolves, with the account the platform shows, once nothing stands
   * between the page and it. `shown` is called once, when the gate first has
   * something to draw, so the caller draws it only then: what stands in the
   * way, or, for a read that is not answered within `GATE_LOADING_DELAY_MS`,
   * that it is asking. A page with nothing drawn says nothing of an account
   * that takes long to read. */
  open(shown: () => void): Promise<string | null> {
    let isShown = false;
    const showOnce = (): void => {
      if (isShown) return;
      isShown = true;
      shown();
    };
    const loadingTimer = setTimeout(showOnce, GATE_LOADING_DELAY_MS);
    const whenOpened = new Promise<string | null>((resolve) => {
      this.opened = (accountId) => {
        clearTimeout(loadingTimer);
        resolve(accountId);
      };
    });
    void this.read(showOnce);
    return whenOpened;
  }

  /** Ask again: after a failure to reach the account, or once it was opened.
   * A gate that is drawn says that it is asking, and nothing more is asked
   * while it is. */
  async read(shown: () => void = () => undefined): Promise<void> {
    if (this.isReading) return;
    this.isReading = true;
    try {
      if (this.state.kind !== "LOADING") {
        this.state = { kind: "LOADING" };
        this.redraw();
      }
      const access = await this.platform.account.access
        .read()
        // A browser that refuses the page its own storage fails the read, and
        // a page with nothing drawn would say nothing of it.
        .catch((thrown: unknown): AccountAccess => ({
          kind: "UNREACHABLE",
          detail: thrown instanceof Error ? thrown.message : String(thrown),
        }));
      if (access.kind === "OPEN") {
        this.opened?.(access.accountId);
        this.opened = null;
        return;
      }
      this.state = access;
      shown();
      this.redraw();
    } finally {
      this.isReading = false;
    }
  }

  /** Enter the master password typed into the gate. */
  async submit(): Promise<void> {
    const state = this.state;
    if (state.kind !== "LOCKED" || this.isBusy) return;
    this.error = "";
    this.isBusy = true;
    this.redraw();
    const unlocked = await this.platform.account.masterPassword.unlock(
      state.accountId,
      this.password,
      this.isRemembered,
    );
    this.isBusy = false;
    // A master password that was removed somewhere else meanwhile is no
    // longer what stands in the way, and the next read finds what is.
    if (unlocked.ok || unlocked.refusal.kind === "NOT_SET") {
      this.password = "";
      await this.read();
      return;
    }
    this.error = unlocked.refusal.message;
    this.redraw();
  }

  /** Go on without the master password the account no longer has. */
  async confirmRemoval(): Promise<void> {
    const state = this.state;
    if (state.kind !== "MASTER_PASSWORD_REMOVED" || this.isBusy) return;
    this.error = "";
    this.isBusy = true;
    this.redraw();
    const confirmed = await this.platform.account.masterPassword.confirmRemoval(
      state.accountId,
    );
    this.isBusy = false;
    if (confirmed.ok) {
      await this.read();
      return;
    }
    this.error = confirmed.refusal.message;
    this.redraw();
  }
}
