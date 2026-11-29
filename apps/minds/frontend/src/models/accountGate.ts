// What stands between the page and its account, as the gate page shows it:
// the account is signed out, or its data key has to be unlocked or made. The
// model asks the adapter and never the platform: one whose pages are served
// with their accounts open answers that nothing stands in the way, and the
// gate is then never drawn.

import m from "mithril";
import type { PlatformAdapter } from "../platform/adapter";
import type { AccountAccess, AccountOpening } from "../platform/account/access";
import { getPlatform } from "../platform/current";

export type AccountGateState =
  { readonly kind: "LOADING" } | Exclude<AccountAccess, { kind: "OPEN" }>;

export class AccountGateModel {
  state: AccountGateState = { kind: "LOADING" };
  password = "";
  confirmPassword = "";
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
   * between the page and it. `shown` is called the first time something
   * does, so the caller draws the gate only then. */
  open(shown: () => void): Promise<string | null> {
    const whenOpened = new Promise<string | null>((resolve) => {
      this.opened = resolve;
    });
    void this.read(shown);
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

  /** Whether the form shown is the one that sets a first master password. */
  get isSettingPassword(): boolean {
    return this.state.kind === "LOCKED" && !this.state.hasMasterPassword;
  }

  async submit(): Promise<void> {
    const state = this.state;
    if (state.kind !== "LOCKED" || this.isBusy) return;
    this.error = "";
    if (this.isSettingPassword && this.password !== this.confirmPassword) {
      this.error = "The passwords do not match.";
      this.redraw();
      return;
    }
    this.isBusy = true;
    this.redraw();
    const access = this.platform.account.access;
    const opening: AccountOpening = await (
      this.isSettingPassword
        ? access.setMasterPassword(this.password, this.isRemembered)
        : access.unlock(this.password, this.isRemembered)
    ).catch((thrown: unknown): AccountOpening => {
      // Opening derives a key in the page and keeps it in the browser's
      // storage, and either can fail outright.
      console.error("The account could not be opened", thrown);
      return {
        isOpened: false,
        error: thrown instanceof Error ? thrown.message : String(thrown),
      };
    });
    this.isBusy = false;
    if (opening.isOpened) {
      this.password = "";
      this.confirmPassword = "";
      await this.read();
      return;
    }
    this.error = opening.error;
    const hasMasterPassword = opening.isMasterPasswordSet;
    if (
      hasMasterPassword !== undefined &&
      hasMasterPassword !== state.hasMasterPassword
    ) {
      // The other form asks for another password than the one typed here.
      this.password = "";
      this.confirmPassword = "";
      this.state = { ...state, hasMasterPassword };
    }
    this.redraw();
  }
}
