// An account's referrals (specs/studio-referrals/spec.md): the link it shares to
// let people skip the signup-code waitlist, how many uses it has left, and whether it has
// asked for more. One model serves the titlebar's new-referrals notice and the
// Referrals section of Settings > Accounts, so opening either clears the notice
// for both.

import m from "mithril";
import type {
  ConnectorReferrals,
  MyReferrals,
} from "../platform/connector/referrals";
import { getPlatform } from "../platform/current";
import type { PlatformAdapter } from "../platform/adapter";
import type { ClientResult } from "../platform/result";

/** How long an account's referrals are trusted before the titlebar reads them
 * again, so a grant made while Studio is open shows up within about a minute. */
export const REFERRALS_REFRESH_MS = 60 * 1000;

/** How many referrals a request asks for unless the person chooses, and the most it may. */
export const DEFAULT_REQUESTED_REFERRALS = 5;
export const MAX_REQUESTED_REFERRALS = 100;

export interface ReferralsState {
  /** The last answer; null until one landed. */
  referrals: MyReferrals | null;
  isLoading: boolean;
  /** Whether the last read failed, which the section words as one fixed line. */
  isReadFailed: boolean;
  /** When the last read finished, answered or not (ms since the epoch); null before one. */
  readAtMs: number | null;
  /** Whether the request form (its optional note and Send) is open. */
  isComposingRequest: boolean;
  /** The note typed into the request form. */
  requestNote: string;
  /** How many referrals the request form asks for. */
  requestedReferrals: number;
  isRequesting: boolean;
  isRequestFailed: boolean;
}

export class ReferralsModel {
  private readonly stateByAccountId = new Map<string, ReferralsState>();
  private readonly platform: () => PlatformAdapter;
  private readonly redraw: () => void;
  private readonly now: () => number;
  private readonly schedule: (run: () => void, delayMs: number) => void;
  /** Accounts with a redraw already scheduled for their next read. */
  private readonly scheduledAccountIds = new Set<string>();

  constructor(
    platform: () => PlatformAdapter = getPlatform,
    redraw: () => void = m.redraw,
    now: () => number = Date.now,
    schedule: (run: () => void, delayMs: number) => void = (run, delayMs) => {
      window.setTimeout(run, delayMs);
    },
  ) {
    this.platform = platform;
    this.redraw = redraw;
    this.now = now;
    this.schedule = schedule;
  }

  stateFor(accountId: string): ReferralsState {
    const existing = this.stateByAccountId.get(accountId);
    if (existing !== undefined) return existing;
    const fresh: ReferralsState = {
      referrals: null,
      isLoading: false,
      isReadFailed: false,
      readAtMs: null,
      isComposingRequest: false,
      requestNote: "",
      requestedReferrals: DEFAULT_REQUESTED_REFERRALS,
      isRequesting: false,
      isRequestFailed: false,
    };
    this.stateByAccountId.set(accountId, fresh);
    return fresh;
  }

  /** Whether the titlebar announces new referrals for the account. */
  hasUnseenReferrals(accountId: string): boolean {
    return this.stateFor(accountId).referrals?.has_unseen_referrals === true;
  }

  /** Read the account's referrals unless a read finished less than
   * REFERRALS_REFRESH_MS ago or one is under way. Safe to call on every draw.
   * It also schedules a redraw for when the next read is due, so an idle
   * window, which draws nothing on its own, still reads again on time. */
  ensureFresh(accountId: string): void {
    this.scheduleNextRead(accountId);
    const state = this.stateFor(accountId);
    if (state.isLoading) return;
    if (
      state.readAtMs !== null &&
      this.now() - state.readAtMs < REFERRALS_REFRESH_MS
    )
      return;
    void this.load(accountId);
  }

  private scheduleNextRead(accountId: string): void {
    if (this.scheduledAccountIds.has(accountId)) return;
    this.scheduledAccountIds.add(accountId);
    this.schedule(() => {
      this.scheduledAccountIds.delete(accountId);
      this.redraw();
    }, REFERRALS_REFRESH_MS);
  }

  async load(accountId: string): Promise<void> {
    const state = this.stateFor(accountId);
    state.isLoading = true;
    const result = await this.ask(accountId, (connector) => connector.get());
    state.isLoading = false;
    state.readAtMs = this.now();
    if (result?.ok === true) {
      state.referrals = result.body;
      state.isReadFailed = false;
    } else {
      state.isReadFailed = true;
    }
    this.redraw();
  }

  /** The Referrals section was shown: read the account's referrals, then end the
   * titlebar's notice when the read says it is up. */
  async open(accountId: string): Promise<void> {
    await this.load(accountId);
    if (this.hasUnseenReferrals(accountId)) await this.markSeen(accountId);
  }

  /** End the titlebar's notice now, and tell the connector. The notice stays
   * down if the connector cannot be told; the next read restores it. */
  async markSeen(accountId: string): Promise<void> {
    const state = this.stateFor(accountId);
    if (state.referrals !== null)
      state.referrals = { ...state.referrals, has_unseen_referrals: false };
    this.redraw();
    const result = await this.ask(accountId, (connector) =>
      connector.markSeen(),
    );
    if (result?.ok === true) state.referrals = result.body;
    this.redraw();
  }

  /** Open the request form, keeping any note typed before it was closed. */
  startRequest(accountId: string): void {
    const state = this.stateFor(accountId);
    state.isComposingRequest = true;
    state.isRequestFailed = false;
  }

  cancelRequest(accountId: string): void {
    const state = this.stateFor(accountId);
    state.isComposingRequest = false;
    state.isRequestFailed = false;
  }

  setRequestNote(accountId: string, note: string): void {
    this.stateFor(accountId).requestNote = note;
  }

  /** Keep the asked-for count within 1 and MAX_REQUESTED_REFERRALS; anything unreadable falls back to the default. */
  setRequestedReferrals(accountId: string, count: number): void {
    const whole = Number.isFinite(count)
      ? Math.round(count)
      : DEFAULT_REQUESTED_REFERRALS;
    this.stateFor(accountId).requestedReferrals = Math.min(
      MAX_REQUESTED_REFERRALS,
      Math.max(1, whole),
    );
  }

  /** Send the request with the form's note (blank sends none). */
  async requestMore(accountId: string): Promise<void> {
    const state = this.stateFor(accountId);
    if (state.isRequesting) return;
    state.isRequesting = true;
    state.isRequestFailed = false;
    this.redraw();
    const note = state.requestNote.trim();
    const requestedReferrals = state.requestedReferrals;
    const result = await this.ask(accountId, (connector) =>
      connector.requestMore(note, requestedReferrals),
    );
    state.isRequesting = false;
    if (result?.ok === true) {
      state.referrals = result.body;
      state.isComposingRequest = false;
      state.requestNote = "";
      state.requestedReferrals = DEFAULT_REQUESTED_REFERRALS;
    } else {
      state.isRequestFailed = true;
    }
    this.redraw();
  }

  private async ask(
    accountId: string,
    call: (referrals: ConnectorReferrals) => Promise<ClientResult<MyReferrals>>,
  ): Promise<ClientResult<MyReferrals> | null> {
    const connector = this.platform().connector(accountId);
    if (connector === null) return null;
    return call(connector.referrals);
  }
}

let sharedReferralsModel: ReferralsModel | null = null;

/** The one referrals model the titlebar and Settings share. */
export function getReferralsModel(): ReferralsModel {
  if (sharedReferralsModel === null) sharedReferralsModel = new ReferralsModel();
  return sharedReferralsModel;
}

export function resetReferralsModelForTests(): void {
  sharedReferralsModel = null;
}
