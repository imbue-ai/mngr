// Settings' Account tab's model: an account's asynchronously-loaded plan/usage
// section and notification preferences (the connector round trips that must
// never block first paint) and the account actions. The account list itself
// is the accounts store's, kept current by the channel. While a backup trim
// runs the plan section re-polls so progress stays visible.
//
// The last plan each account loaded is kept for the life of the window, so
// reopening the page shows it at once while a fresh read replaces it. It is
// held in memory rather than localStorage: the backend takes a new port each
// launch, so the page's origin (and its storage) changes with it.
//
// Logging out and trimming backups are posts of form fields whose success is
// a redirect to the SPA index, so the result's `ok` is the success signal.
// The server republishes the accounts frame after logout, which is what
// updates the list.
//
// The notification preferences and the plan switch go to the connector under
// the account, and what its answers mean to the page is read here.
//
// Each account's "Master password" section has a model of its own
// (`masterPassword.ts`), and so does its profile block (`accountProfile.ts`);
// this one hands the card both.

import m from "mithril";
import type { UiAccountEntry } from "../platform/feed/messages";
import { askComputer } from "../platform/adapter";
import type { PlatformAdapter } from "../platform/adapter";
import { noAnswerReasonOf } from "../platform/answers";
import type { ConnectorClient } from "../platform/connector/client";
import {
  connectorFailureOf,
  connectorReadFailureKindOf,
} from "../platform/connector/failure";
import type { NotificationPreferences } from "../platform/connector/notificationPreferences";
import { planSwitchRefusalReasonOf } from "../platform/connector/plan";
import { getPlatform } from "../platform/current";
import { outcomeOf } from "../platform/result";
import type { ClientResult } from "../platform/result";
import type { RequestOutcome, RequestResult, UserFacingError } from "./errors";
import {
  TextResponseBody,
  WINDOW_LOGIN_LAPSED_SENTENCE,
  errorFromSentenceResponse,
  fallbackErrorSentence,
  responseDetails,
} from "./errors";
import { AccountProfileModel } from "./accountProfile";
import { forgetHelpDraftsOf } from "./help";
import { MasterPasswordSectionModel } from "./masterPassword";
import { isReconnectNeeded } from "./reconnect";

export interface PlanUsageRow {
  label: string;
  used: string;
  limit: string;
  note: string;
}

export interface AccountPlanView {
  plan_name: string;
  plan_display_name: string;
  available_plans: string[];
  usage_rows: PlanUsageRow[];
  is_over_storage_quota: boolean;
  is_at_bucket_quota: boolean;
  /** The account holds at least one share: the shared-workspaces page has
   * something to review (and a leaked share to remove, if any). */
  is_sharing_workspaces: boolean;
}

export interface TrimStatus {
  is_running: boolean;
  detail: string;
  /** What went wrong, for See details, when the cleanup could not finish. */
  error_detail: string;
}

/** Why an account's plan or notification settings could not be read. All
 * but WINDOW_LOGIN_LAPSED say what Imbue Cloud did with the read; that one is
 * the app on this computer refusing this window because its own login has
 * lapsed. */
export type AccountReadFailureKind = RouteFailureKind | "WINDOW_LOGIN_LAPSED";

const ROUTE_FAILURE_KINDS = [
  "NOT_SIGNED_IN",
  "NOT_CONFIGURED",
  "SESSION_REJECTED",
  "EMAIL_NOT_VERIFIED",
  "CLIENT_TOO_OLD",
  "FAILED",
] as const;

type RouteFailureKind = (typeof ROUTE_FAILURE_KINDS)[number];

function isRouteFailureKind(kind: unknown): kind is RouteFailureKind {
  return (ROUTE_FAILURE_KINDS as readonly unknown[]).includes(kind);
}

export interface AccountReadFailure {
  kind: AccountReadFailureKind;
  /** The underlying error, for See details. */
  details: string;
}

export interface AccountPlanState {
  isLoaded: boolean;
  isUnavailable: boolean;
  /** The plan shown is a previous visit's, and a fresh read is in flight. */
  isRefreshing: boolean;
  /** The last read failed, so the plan shown is an older one. */
  isRefreshFailed: boolean;
  /** Why the last read failed; null after a successful one. */
  readFailure: AccountReadFailure | null;
  planView: AccountPlanView | null;
  trimStatus: TrimStatus | null;
  privacyPolicyUrl: string;
}

interface CachedAccountPlan {
  planView: AccountPlanView;
  privacyPolicyUrl: string;
}

/** The account's notification channels on Imbue Cloud. Only email is
 * switchable from here; in-app stays as it is until that channel exists. */
export interface NotificationChannels {
  email_enabled: boolean;
  in_app_enabled: boolean;
}

export interface NotificationPreferencesState {
  isLoaded: boolean;
  /** null once loaded means they could not be read; readFailure says why. */
  channels: NotificationChannels | null;
  readFailure: AccountReadFailure | null;
  isWriting: boolean;
}

const TRIM_POLL_MS = 4000;

// Shared by every mount of the page. Trim status is not kept: it is the
// backend's live state, and a stale "running" would be wrong.
const cachedPlanByUserId = new Map<string, CachedAccountPlan>();

export function clearAccountPlanCacheForTests(): void {
  cachedPlanByUserId.clear();
}

type ScheduleLike = (callback: () => void, delayMs: number) => void;

export class AccountsDetailModel {
  actionError: UserFacingError | null = null;
  /** Repeats the action behind `actionError`, for a failure that trying again can fix. */
  actionErrorRetry: (() => void) | null = null;
  planByUserId = new Map<string, AccountPlanState>();
  notificationPreferencesByUserId = new Map<
    string,
    NotificationPreferencesState
  >();
  loggingOutUserIds = new Set<string>();
  switchingPlanUserIds = new Set<string>();
  private masterPasswordByUserId = new Map<
    string,
    MasterPasswordSectionModel
  >();
  private profileByUserId = new Map<string, AccountProfileModel>();

  private readonly platform: PlatformAdapter;
  private readonly redraw: () => void;
  private readonly schedule: ScheduleLike;
  private isDisposed = false;
  // The user ids listed as of the last syncAccounts.
  private listedUserIds = new Set<string>();

  constructor(
    platform: PlatformAdapter = getPlatform(),
    redraw: () => void = m.redraw,
    schedule: ScheduleLike = (callback, delayMs) => {
      setTimeout(callback, delayMs);
    },
  ) {
    this.platform = platform;
    this.redraw = redraw;
    this.schedule = schedule;
  }

  dispose(): void {
    this.isDisposed = true;
  }

  /** Load the plan section and the notification preferences of each account
   * that is newly listed (the window's account, once the page shows it),
   * dropping its old answers. The cached plan, when there is one, is shown
   * until the read lands. A cached plan is kept for as long as its account is
   * signed in, so a window that moves between two accounts shows each one's
   * at once. */
  syncAccounts(
    accounts: readonly UiAccountEntry[],
    signedInUserIds: readonly string[] = accounts.map(
      (account) => account.user_id,
    ),
  ): void {
    const previous = this.listedUserIds;
    this.listedUserIds = new Set(accounts.map((account) => account.user_id));
    for (const userId of cachedPlanByUserId.keys()) {
      if (!signedInUserIds.includes(userId)) cachedPlanByUserId.delete(userId);
    }
    for (const account of accounts) {
      if (!previous.has(account.user_id)) {
        this.planByUserId.delete(account.user_id);
        this.notificationPreferencesByUserId.delete(account.user_id);
        const cached = cachedPlanByUserId.get(account.user_id);
        if (cached !== undefined) {
          const state = this.planStateFor(account.user_id);
          state.isLoaded = true;
          state.isRefreshing = true;
          state.planView = cached.planView;
          state.privacyPolicyUrl = cached.privacyPolicyUrl;
        }
        void this.loadPlan(account.user_id);
        void this.loadNotificationPreferences(account.user_id);
      }
    }
  }

  notificationPreferencesFor(userId: string): NotificationPreferencesState {
    const existing = this.notificationPreferencesByUserId.get(userId);
    if (existing !== undefined) return existing;
    const fresh: NotificationPreferencesState = {
      isLoaded: false,
      channels: null,
      readFailure: null,
      isWriting: false,
    };
    this.notificationPreferencesByUserId.set(userId, fresh);
    return fresh;
  }

  async loadNotificationPreferences(userId: string): Promise<void> {
    if (this.isDisposed) return;
    const state = this.notificationPreferencesFor(userId);
    const read = await this.askForNotificationChannels(userId, (connector) =>
      connector.notificationPreferences.get(),
    );
    state.channels = read.channels;
    state.readFailure = read.failure;
    state.isLoaded = true;
    this.redraw();
  }

  /** Turn the account's notification email on or off. The email an account
   * needs, such as a password reset, is never governed by this switch. */
  async setEmailNotifications(
    userId: string,
    isEnabled: boolean,
  ): Promise<void> {
    const state = this.notificationPreferencesFor(userId);
    if (state.isWriting || state.channels === null) return;
    state.isWriting = true;
    this.actionError = null;
    this.actionErrorRetry = null;
    this.redraw();
    const { channels, failure } = await this.askForNotificationChannels(
      userId,
      (connector) =>
        // Only the channel switched here is named: the connector keeps the
        // others as it stores them.
        connector.notificationPreferences.set({ email_enabled: isEnabled }),
    );
    if (failure === null) {
      state.channels = channels;
    } else if (failure.kind === "FAILED") {
      this.actionError = {
        message: fallbackErrorSentence(
          "Couldn't save your notification setting",
        ),
        details: failure.details,
      };
      this.actionErrorRetry = () =>
        void this.setEmailNotifications(userId, isEnabled);
    } else {
      // The write passes the same sign-in checks as the read, so any other
      // cause leaves the section unreadable too, and the card's read notice
      // offers its remedy (Sign in, Restart Imbue Studio).
      state.channels = null;
      state.readFailure = failure;
    }
    state.isWriting = false;
    this.redraw();
  }

  /** One call for an account's notification channels, read into the channels
   * it answered or why it answered none. */
  private async askForNotificationChannels(
    userId: string,
    ask: (
      connector: ConnectorClient,
    ) => Promise<ClientResult<NotificationPreferences>>,
  ): Promise<NotificationChannelsAnswer> {
    const connector = this.platform.connector(userId);
    if (connector === null) {
      return {
        channels: null,
        failure: { kind: "NOT_SIGNED_IN", details: NOT_SIGNED_IN_DETAILS },
      };
    }
    return notificationChannelsAnswer(await ask(connector));
  }

  /** The account's "Master password" section. The card opens it each time
   * it is mounted, which reads its status, so nothing is read here. */
  masterPasswordFor(userId: string): MasterPasswordSectionModel {
    const existing = this.masterPasswordByUserId.get(userId);
    if (existing !== undefined) return existing;
    const fresh = new MasterPasswordSectionModel(
      userId,
      this.platform,
      this.redraw,
    );
    this.masterPasswordByUserId.set(userId, fresh);
    return fresh;
  }

  /** The account's profile block: its display name and picture, and their changes. */
  profileFor(userId: string): AccountProfileModel {
    const existing = this.profileByUserId.get(userId);
    if (existing !== undefined) return existing;
    const fresh = new AccountProfileModel(userId, this.platform, this.redraw);
    this.profileByUserId.set(userId, fresh);
    return fresh;
  }

  planStateFor(userId: string): AccountPlanState {
    const existing = this.planByUserId.get(userId);
    if (existing !== undefined) return existing;
    const fresh: AccountPlanState = {
      isLoaded: false,
      isUnavailable: false,
      isRefreshing: false,
      isRefreshFailed: false,
      readFailure: null,
      planView: null,
      trimStatus: null,
      privacyPolicyUrl: "",
    };
    this.planByUserId.set(userId, fresh);
    return fresh;
  }

  async loadPlan(userId: string): Promise<void> {
    if (this.isDisposed) return;
    const state = this.planStateFor(userId);
    const read = accountSectionRead<{
      plan_view: AccountPlanView | null;
      trim_status: TrimStatus | null;
      privacy_policy_url?: string;
    }>(await this.platform.account.plan.get(userId));
    const payload = read.body;
    if (payload === null) {
      markReadFailed(state, read.failure ?? failureInBody(null));
      this.redraw();
      return;
    }
    state.trimStatus = payload.trim_status;
    state.privacyPolicyUrl = payload.privacy_policy_url ?? "";
    if (payload.plan_view === null) {
      markReadFailed(state, failureInBody(payload));
    } else {
      state.isLoaded = true;
      state.isUnavailable = false;
      state.isRefreshing = false;
      state.isRefreshFailed = false;
      state.readFailure = null;
      state.planView = payload.plan_view;
      cachedPlanByUserId.set(userId, {
        planView: payload.plan_view,
        privacyPolicyUrl: state.privacyPolicyUrl,
      });
    }
    if (payload.trim_status?.is_running && !this.isDisposed) {
      this.schedule(() => void this.loadPlan(userId), TRIM_POLL_MS);
    }
    this.redraw();
  }

  /** Send one of the account actions, reporting whether it succeeded.
   * `whatFailed` names the action for the page error ("Couldn't log out
   * <email>"); a refusal the route words itself replaces it. */
  private async submitAccountAction(
    send: () => Promise<RequestResult>,
    whatFailed: string,
  ): Promise<boolean> {
    this.actionError = null;
    this.actionErrorRetry = null;
    const result = await send();
    if (result.ok) return true;
    if (result.status === 0) {
      this.actionError = {
        message: fallbackErrorSentence(whatFailed),
        details: `No response. ${noAnswerReasonOf(result)}`,
      };
      this.redraw();
      return false;
    }
    this.actionError = errorFromSentenceResponse(whatFailed, result);
    this.redraw();
    return false;
  }

  async logOut(userId: string, email: string): Promise<void> {
    // Logging out runs a subprocess server-side (several seconds); the card's
    // button reads this set to show a busy state and swallow double-clicks.
    if (this.loggingOutUserIds.has(userId)) return;
    this.loggingOutUserIds.add(userId);
    this.redraw();
    // Before the request: the web reloads the page as its sign-out lands.
    forgetHelpDraftsOf(userId);
    try {
      await this.submitAccountAction(
        () => this.platform.account.sessions.signOut(userId),
        `Couldn't log out ${email}`,
      );
    } finally {
      this.loggingOutUserIds.delete(userId);
      this.redraw();
    }
  }

  isLoggingOut(userId: string): boolean {
    return this.loggingOutUserIds.has(userId);
  }

  /** `planLabel` is the plan as the page names it ("Basic" for free). */
  async switchPlan(
    userId: string,
    email: string,
    plan: string,
    planLabel: string,
  ): Promise<void> {
    // Switching runs a connector round trip plus a plan reload (several
    // seconds); the card's button reads this set to show a busy state and
    // swallow double-clicks, like the log-out button.
    if (this.switchingPlanUserIds.has(userId)) return;
    this.switchingPlanUserIds.add(userId);
    this.redraw();
    try {
      this.actionError = null;
      this.actionErrorRetry = null;
      const whatFailed = `Couldn't switch ${email} to the ${planLabel} plan`;
      const connector = this.platform.connector(userId);
      if (connector === null) {
        this.actionError = {
          message: fallbackErrorSentence(whatFailed),
          details: NOT_SIGNED_IN_DETAILS,
        };
        return;
      }
      const result = await connector.plan.set(plan);
      if (result.ok) {
        await this.loadPlan(userId);
        return;
      }
      const refusalReason = planSwitchRefusalReasonOf(result);
      // A stated reason is Imbue Cloud's own, which no retry changes.
      this.actionError =
        refusalReason === null
          ? {
              message: fallbackErrorSentence(whatFailed),
              details: responseDetails(result),
            }
          : {
              message: `Imbue Cloud won't switch ${email} to the ${planLabel} plan. It said: "${refusalReason}"`,
              details: `HTTP ${result.status}`,
            };
    } finally {
      this.switchingPlanUserIds.delete(userId);
      this.redraw();
    }
  }

  isSwitchingPlan(userId: string): boolean {
    return this.switchingPlanUserIds.has(userId);
  }

  async trimBackups(userId: string): Promise<void> {
    await this.submitAccountAction(
      () =>
        askComputer(this.platform, "hasComputer", (computer) =>
          computer.backupTrim.start(userId),
        ),
      "Couldn't start freeing up backup space",
    );
    await this.loadPlan(userId);
  }
}

/** A plan already on screen stays there, marked as not current; with none
 * the section reads as unavailable. */
function markReadFailed(
  state: AccountPlanState,
  failure: AccountReadFailure,
): void {
  state.isLoaded = true;
  state.isRefreshing = false;
  state.readFailure = failure;
  if (state.planView === null) {
    state.isUnavailable = true;
  } else {
    state.isRefreshFailed = true;
  }
}

interface AccountSectionRead<T> {
  /** The route's answer, or null when there was no usable one. */
  body: T | null;
  /** Why there was no usable answer; null when there was. */
  failure: AccountReadFailure | null;
}

/** The answer to a read of one of an account card's sections from the app on
 * this computer. A refusal of the window's own login is told apart, since
 * only a restart fixes it. */
function accountSectionRead<T>(result: RequestResult): AccountSectionRead<T> {
  if (!result.ok && result.status === 0) {
    return {
      body: null,
      failure: {
        kind: "FAILED",
        details: `No response. ${noAnswerReasonOf(result)}`,
      },
    };
  }
  const outcome = outcomeOf(result);
  const body = outcome.body;
  if (!result.ok) {
    return {
      body: null,
      failure: {
        kind: isReconnectNeeded(outcome) ? "WINDOW_LOGIN_LAPSED" : "FAILED",
        details: responseDetails(outcome),
      },
    };
  }
  if (
    body === null ||
    typeof body !== "object" ||
    body instanceof TextResponseBody
  ) {
    return {
      body: null,
      failure: {
        kind: "FAILED",
        details: responseDetails(outcome),
      },
    };
  }
  return { body: body as T, failure: null };
}

/** What a read or a write of an account's notification channels came to. */
type NotificationChannelsAnswer =
  | { channels: NotificationChannels; failure: null }
  | { channels: null; failure: AccountReadFailure };

/** Behind See details for an account the connector cannot be asked about
 * from here. */
const NOT_SIGNED_IN_DETAILS = "This account is not signed in on this computer.";

/** Why a call to the connector for one of the card's sections failed. A
 * refusal of the window's own login is told apart, since only a restart
 * fixes it. */
function connectorSectionFailure(outcome: RequestOutcome): AccountReadFailure {
  const sentence = connectorFailureOf(outcome).message;
  const status =
    outcome.status === 0 ? "No response." : `HTTP ${outcome.status}`;
  return {
    kind: isReconnectNeeded(outcome)
      ? "WINDOW_LOGIN_LAPSED"
      : connectorReadFailureKindOf(outcome),
    details: sentence || status,
  };
}

function notificationChannelsAnswer(
  result: ClientResult<NotificationPreferences>,
): NotificationChannelsAnswer {
  if (!result.ok)
    return { channels: null, failure: connectorSectionFailure(result) };
  const body: Partial<NotificationPreferences> | null = result.body ?? null;
  const isEmailEnabled = body?.email_enabled;
  const isInAppEnabled = body?.in_app_enabled;
  if (
    typeof isEmailEnabled !== "boolean" ||
    typeof isInAppEnabled !== "boolean"
  )
    return {
      channels: null,
      failure: { kind: "FAILED", details: `HTTP ${result.status}` },
    };
  return {
    channels: { email_enabled: isEmailEnabled, in_app_enabled: isInAppEnabled },
    failure: null,
  };
}

/** The failure a section's answer carries alongside its empty value. */
function failureInBody(body: unknown): AccountReadFailure {
  const failure =
    body !== null && typeof body === "object"
      ? (body as { failure?: unknown }).failure
      : undefined;
  if (failure === null || typeof failure !== "object") {
    return { kind: "FAILED", details: "" };
  }
  const { kind, detail } = failure as { kind?: unknown; detail?: unknown };
  return {
    kind: isRouteFailureKind(kind) ? kind : "FAILED",
    details: typeof detail === "string" ? detail : "",
  };
}

/** What failed, for the sentences below: the plan area, the notification row,
 * or both when they failed for the same reason and share one notice. */
export type AccountSection =
  "plan" | "notifications" | "plan-and-notifications";

const SECTION_NOUN: Record<AccountSection, string> = {
  plan: "your plan and usage",
  notifications: "your notification settings",
  "plan-and-notifications": "your plan, usage and notification settings",
};

const SECTION_SHORT_NOUN: Record<AccountSection, string> = {
  plan: "your plan",
  notifications: "your notification settings",
  "plan-and-notifications": "your plan and notification settings",
};

/** The card's sentence for a section that could not be read. */
export function accountReadError(
  section: AccountSection,
  failure: AccountReadFailure,
): UserFacingError {
  const noun = SECTION_SHORT_NOUN[section];
  const details = failure.details;
  switch (failure.kind) {
    case "SESSION_REJECTED":
      return {
        message: `Your Imbue Cloud sign-in has expired. *Sign in again* to see ${noun}.`,
        details,
      };
    case "EMAIL_NOT_VERIFIED":
      return {
        message:
          `Imbue Cloud needs your email address verified before it shows ${noun}. ` +
          "*Click the link in the verification email, then try again.*",
        details,
      };
    case "CLIENT_TOO_OLD":
      return {
        message: `This version of Imbue Studio is too old to show ${noun}. *Update Imbue Studio.*`,
        details,
      };
    case "NOT_CONFIGURED":
      return {
        message: `This copy of Imbue Studio isn't set up for Imbue Cloud, so it can't show ${noun}.`,
        details,
      };
    case "WINDOW_LOGIN_LAPSED":
      return { message: WINDOW_LOGIN_LAPSED_SENTENCE, details };
    case "NOT_SIGNED_IN":
    case "FAILED":
      return {
        message: fallbackErrorSentence(
          `Couldn't load ${SECTION_NOUN[section]}`,
        ),
        details,
      };
  }
}
