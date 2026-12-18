// Help model: the bug-report and agent-assist flows.
//
// It holds the modes (agent help vs report), the blocking assist spawn with
// its loading/error swap, the report with the Sentry event-id confirmation,
// and the sticky remote-access checkbox. The open_help channel message stages
// a pending launch here (via setPendingHelpLaunch) before the shell routes to
// /help.

import type { PlatformAdapter } from "../platform/adapter";
import { getPlatform } from "../platform/current";
import {
  assistChatError,
  assistChatFailureReason,
  startAssistChat,
} from "./assistChat";
import type { AssistChatFailureReason } from "./assistChat";
import { TextResponseBody, bugReportTextFor } from "./errors";
import type { UserFacingError } from "./errors";

export interface HelpLaunchContext {
  workspaceAgentId: string;
  isAssistAvailable: boolean;
  description: string;
  isAgentReport: boolean;
  workspaceName: string;
  /** What an error display attached when its "Report a bug" opened this
   * form: the sentence the user saw and everything under it; "" for none. */
  errorDetails: string;
  /** The workspace that error was about, when it is not the one the form
   * floats over: the report collects from it, while the route keeps naming
   * the surface behind the form. "" when the error is about that surface. */
  errorWorkspaceAgentId: string;
}

const EMPTY_LAUNCH: HelpLaunchContext = {
  workspaceAgentId: "",
  isAssistAvailable: false,
  description: "",
  isAgentReport: false,
  workspaceName: "",
  errorDetails: "",
  errorWorkspaceAgentId: "",
};

// Staged by the open_help handler just before routing to /help; consumed
// exactly once, by the page that opens (or is already open) for its machine.
let pendingLaunch: HelpLaunchContext | null = null;

export function setPendingHelpLaunch(launch: Partial<HelpLaunchContext>): void {
  pendingLaunch = { ...EMPTY_LAUNCH, ...launch };
}

export function takePendingHelpLaunch(): HelpLaunchContext | null {
  const taken = pendingLaunch;
  pendingLaunch = null;
  return taken;
}

/** What a form closed unsent held, kept per account and per machine the
 * launch named ("" for none) so the next plain "Report a bug" there reopens it
 * rather than an empty form. An agent's diagnosis reaches the form only once, through the staged
 * launch, so this is the only copy of it once the form is closed. */
interface HelpDraft {
  launch: HelpLaunchContext;
  description: string;
  mode: HelpMode;
}

// Drafts live in this page's memory and, best effort, in storage that
// outlasts a reload. Memory is read first: it is what this page last wrote,
// even where the storage refused the write.
const drafts = new Map<string, StoredDraft>();

const STORED_DRAFTS_KEY = "minds.help.drafts";
/** Bumped whenever what a stored draft means changes without its shape
 * changing; a stored set of another version is never read. */
const STORED_DRAFTS_VERSION = 2;
/** A draft older than this is a report about a past problem: never reopened. */
const DRAFT_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;

interface StoredDraft extends HelpDraft {
  savedAt: number;
  /** The account whose form held it. A draft is reopened only for that
   * account, so one left in a shared browser never reaches the next account
   * signed in there. */
  accountId: string;
}

/** Where a draft is kept: one per machine, for each account. */
function draftKeyOf(accountId: string, workspaceAgentId: string): string {
  return JSON.stringify([accountId, workspaceAgentId]);
}

type DraftStorage = Pick<Storage, "getItem" | "setItem">;

/** Drop every draft this page holds in memory, as a reload does; for tests,
 * which share this module's state. */
export function forgetHelpDrafts(): void {
  drafts.clear();
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** A stored launch, only if it has every field the launch has now, each of
 * the type it has now; checked against `EMPTY_LAUNCH`, so a field added,
 * retyped or renamed since it was stored makes it unreadable. */
function parseStoredLaunch(value: unknown): HelpLaunchContext | null {
  if (!isRecord(value)) return null;
  const launch: Record<string, unknown> = {};
  for (const [key, empty] of Object.entries(EMPTY_LAUNCH)) {
    if (typeof value[key] !== typeof empty) return null;
    launch[key] = value[key];
  }
  return launch as unknown as HelpLaunchContext;
}

function isDraftFresh(savedAt: number, now: number): boolean {
  return savedAt <= now && now - savedAt <= DRAFT_MAX_AGE_MS;
}

function parseStoredDraft(value: unknown, now: number): StoredDraft | null {
  if (!isRecord(value)) return null;
  const { savedAt, description, mode, accountId } = value;
  if (
    typeof savedAt !== "number" ||
    !Number.isFinite(savedAt) ||
    !isDraftFresh(savedAt, now)
  )
    return null;
  if (typeof description !== "string") return null;
  if (typeof accountId !== "string") return null;
  if (mode !== "agent" && mode !== "report") return null;
  const launch = parseStoredLaunch(value.launch);
  if (launch === null) return null;
  const draft: StoredDraft = { launch, description, mode, savedAt, accountId };
  return hasDraftContent(draft) ? draft : null;
}

/** Every stored draft that is still readable; each one that is not is left
 * out alone, and a store that cannot be read at all reads as empty. */
function readStoredDrafts(storage: DraftStorage): Map<string, StoredDraft> {
  const stored = new Map<string, StoredDraft>();
  try {
    const raw = storage.getItem(STORED_DRAFTS_KEY);
    if (raw === null) return stored;
    const parsed: unknown = JSON.parse(raw);
    if (
      !isRecord(parsed) ||
      parsed.version !== STORED_DRAFTS_VERSION ||
      !isRecord(parsed.drafts)
    )
      return stored;
    const now = Date.now();
    for (const [key, value] of Object.entries(parsed.drafts)) {
      const draft = parseStoredDraft(value, now);
      if (draft !== null) stored.set(key, draft);
    }
  } catch {
    // Unreadable storage holds no draft; memory still does.
  }
  return stored;
}

function readDraft(
  storage: DraftStorage,
  accountId: string,
  workspaceAgentId: string,
): HelpDraft | null {
  const key = draftKeyOf(accountId, workspaceAgentId);
  const draft =
    drafts.get(key) ?? readStoredDrafts(storage).get(key) ?? undefined;
  if (draft === undefined || draft.accountId !== accountId) return null;
  return isDraftFresh(draft.savedAt, Date.now()) ? draft : null;
}

/** Apply `change` to the drafts in memory and, best effort, in storage,
 * rewriting the stored set without anything no longer readable. */
function changeDrafts(
  storage: DraftStorage,
  change: (kept: Map<string, StoredDraft>) => void,
): void {
  change(drafts);
  try {
    const stored = readStoredDrafts(storage);
    change(stored);
    storage.setItem(
      STORED_DRAFTS_KEY,
      JSON.stringify({
        version: STORED_DRAFTS_VERSION,
        drafts: Object.fromEntries(stored),
      }),
    );
  } catch {
    // Kept in memory for this page alone.
  }
}

/** Keep `draft` for `accountId` and `workspaceAgentId` (null: drop it). */
function writeDraft(
  storage: DraftStorage,
  accountId: string,
  workspaceAgentId: string,
  draft: HelpDraft | null,
): void {
  const key = draftKeyOf(accountId, workspaceAgentId);
  changeDrafts(storage, (kept) => {
    if (draft === null) kept.delete(key);
    else kept.set(key, { ...draft, savedAt: Date.now(), accountId });
  });
}

/** Drop every draft `accountId` holds, as it signs out. */
export function forgetHelpDraftsOf(
  accountId: string,
  storage: DraftStorage = pageStorage(),
): void {
  changeDrafts(storage, (kept) => {
    for (const [key, draft] of kept)
      if (draft.accountId === accountId) kept.delete(key);
  });
}

/** Storage that holds nothing and refuses every write. */
const REFUSING_STORAGE: DraftStorage = {
  getItem: () => null,
  setItem: () => {
    throw new Error("storage unavailable");
  },
};

/** The page's own storage; a browser that refuses even its name gets one
 * that refuses each read and write, which the drafts survive. */
function pageStorage(): DraftStorage {
  try {
    return localStorage;
  } catch {
    return REFUSING_STORAGE;
  }
}

function hasDraftContent(draft: HelpDraft): boolean {
  return draft.description.trim() !== "" || hasOwnContent(draft.launch);
}

/** Whether a launch brings content of its own, which a new report about it
 * must show instead of an older draft. */
function hasOwnContent(launch: HelpLaunchContext): boolean {
  return launch.description !== "" || launch.errorDetails !== "";
}

/** The machine a staged launch is for ("" for none), or null when nothing is
 * staged. Does not consume it. */
export function stagedHelpLaunchWorkspace(): string | null {
  return pendingLaunch?.workspaceAgentId ?? null;
}

/** Whether a launch is staged for the /help route naming `routeWorkspace`
 * (undefined for a route that names no machine). Does not consume it. */
export function isHelpLaunchStagedFor(
  routeWorkspace: string | undefined,
): boolean {
  return (
    pendingLaunch !== null && isLaunchForRoute(pendingLaunch, routeWorkspace)
  );
}

function isLaunchForRoute(
  launch: HelpLaunchContext,
  routeWorkspace: string | undefined,
): boolean {
  return launch.workspaceAgentId === (routeWorkspace ?? "");
}

/** The /help route's own query params, as read off the route (absent = undefined). */
export interface HelpRouteParams {
  workspace?: string;
  assist?: string;
  description?: string;
  agent_report?: string;
  workspace_name?: string;
}

/**
 * Settle what the arriving /help page launches with: the route's params over
 * the launch staged for it, field by field. A route that names no machine and
 * carries no report of its own, with nothing staged, leaves the page on its
 * defaults.
 *
 * Field by field rather than whole: the agent-report flow supplies both
 * halves. `?workspace=` has to be in the route because it is the only thing
 * that keeps that machine mounted behind the modal, while the diagnosis is far
 * too large for a URL and rides the staged launch -- so a route that names the
 * machine must not blank the description staged alongside it.
 *
 * Only the launch staged for THIS machine, though: a launch naming another one
 * is not this route's, and merging it would address the form (and the logs and
 * transcript the report collects) to the machine the route names while filling
 * it with what the other machine said. A route naming no machine takes only a
 * launch that names none either.
 */
export function stageHelpLaunchFromRoute(params: HelpRouteParams): void {
  const stagedForAnyMachine = takePendingHelpLaunch();
  const staged =
    stagedForAnyMachine !== null &&
    isLaunchForRoute(stagedForAnyMachine, params.workspace)
      ? stagedForAnyMachine
      : null;
  if (
    staged === null &&
    !params.workspace &&
    !params.description &&
    !params.agent_report
  )
    return;
  const base = staged ?? EMPTY_LAUNCH;
  setPendingHelpLaunch({
    workspaceAgentId: params.workspace ?? base.workspaceAgentId,
    isAssistAvailable:
      params.assist === undefined
        ? base.isAssistAvailable
        : params.assist === "1",
    description: params.description ?? base.description,
    isAgentReport:
      params.agent_report === undefined
        ? base.isAgentReport
        : params.agent_report === "1",
    workspaceName: params.workspace_name ?? base.workspaceName,
    errorDetails: base.errorDetails,
    errorWorkspaceAgentId: base.errorWorkspaceAgentId,
  });
}

const STICKY_REMOTE_ACCESS_KEY = "minds.help.help-remote-access";
const STICKY_INCLUDE_LOGS_KEY = "minds.help.help-include-logs";
const STICKY_INCLUDE_TRANSCRIPT_KEY = "minds.help.help-include-transcript";

export type HelpMode = "agent" | "report";
export type HelpPhase = "form" | "agent_loading" | "agent_error" | "sent";

export interface HelpModelOptions {
  platform?: PlatformAdapter;
  onClose?: () => void;
  redraw?: () => void;
  storage?: Pick<Storage, "getItem" | "setItem">;
  /** The account whose window the form is in, which its draft is kept for;
   * "" when left out. */
  accountId?: string;
  /** Injectable clipboard write, for tests; defaults to navigator.clipboard. */
  clipboardWrite?: (text: string) => Promise<void>;
  /** Whether the launch's workspace is the account's own (every workspace is,
   * by default). One shared with the account is someone else's: the desktop
   * refuses every owner action naming it, so a launch over it is filed as the
   * device's own report, with no agent to ask. */
  isWorkspaceOwned?: (workspaceAgentId: string) => boolean;
}

// How long the report-ID chip flashes its copied confirmation, matching the
// share-link chip's flash.
const COPY_FLASH_MS = 1200;

export class HelpModel {
  launch: HelpLaunchContext = EMPTY_LAUNCH;
  mode: HelpMode = "report";
  phase: HelpPhase = "form";
  description = "";
  isRemoteAccessAllowed = false;
  isLogsIncluded = true;
  isTranscriptIncluded = true;
  statusMessage: string | null = null;
  isStatusError = false;
  /** Why the agent could not be started; set in the agent_error phase. */
  agentError: UserFacingError | null = null;
  agentErrorReason: AssistChatFailureReason | null = null;
  sentEventId: string | null = null;
  isAttachedDetailsOpen = true;
  isReportIdCopied = false;
  private copyFlashTimer: ReturnType<typeof setTimeout> | null = null;
  isSubmitBusy = false;
  private isReportInFlight = false;
  private isSendFailed = false;

  /** Whether the form delivered what it held: a report sent or an agent
   * started with it. */
  private isDelivered = false;
  /** The machine the launch named as it arrived, before ownership cleared
   * it: the key its draft is kept under. */
  private readonly draftKey: string;
  /** The launch this open brought, before any reopened draft replaced it. */
  private arrivingLaunch: HelpLaunchContext = EMPTY_LAUNCH;
  /** Whether the form reopened a draft rather than what this open brought. */
  isDraftRestored = false;

  private readonly options: HelpModelOptions;

  constructor(options: HelpModelOptions = {}) {
    this.options = options;
    const staged = takePendingHelpLaunch();
    if (staged !== null) this.arrivingLaunch = staged;
    this.draftKey = this.arrivingLaunch.workspaceAgentId;
    const draft = readDraft(this.draftStorage(), this.accountId, this.draftKey);
    this.settleLaunch(
      draft !== null && !hasOwnContent(this.arrivingLaunch) ? draft : null,
    );
    const stored = this.readSticky(STICKY_REMOTE_ACCESS_KEY);
    if (stored !== null) this.isRemoteAccessAllowed = stored === "true";
    const storedLogs = this.readSticky(STICKY_INCLUDE_LOGS_KEY);
    if (storedLogs !== null) this.isLogsIncluded = storedLogs === "true";
    const storedTranscript = this.readSticky(STICKY_INCLUDE_TRANSCRIPT_KEY);
    if (storedTranscript !== null)
      this.isTranscriptIncluded = storedTranscript === "true";
  }

  /** Settle the form from the arriving launch, or from `restored` over it. */
  private settleLaunch(restored: HelpDraft | null): void {
    this.isDraftRestored = restored !== null;
    this.launch = this.arrivingLaunch;
    // Agent help is offered now only where both the draft's launch and this
    // one allow it: this one reflects the workspace's health as of this open.
    if (restored !== null)
      this.launch = {
        ...restored.launch,
        isAssistAvailable:
          restored.launch.isAssistAvailable && this.launch.isAssistAvailable,
      };
    if (
      this.launch.workspaceAgentId !== "" &&
      !(this.options.isWorkspaceOwned?.(this.launch.workspaceAgentId) ?? true)
    ) {
      this.launch = {
        ...this.launch,
        workspaceAgentId: "",
        isAssistAvailable: false,
      };
    }
    // A launch may say an agent can help where this platform starts none.
    if (!this.isAgentHelpOffered && this.launch.isAssistAvailable)
      this.launch = { ...this.launch, isAssistAvailable: false };
    this.description = this.launch.description;
    if (restored !== null) this.description = restored.description;
    // Agent help is the default when available -- except for an /assist
    // agent's escalated diagnosis (pre-filled description), which must land
    // on the report form for a human to review (legacy parity), and for a
    // "Report a bug" pressed on an error, which asked for the report.
    this.mode =
      this.launch.isAssistAvailable &&
      !this.launch.description &&
      !this.launch.errorDetails
        ? "agent"
        : "report";
    if (restored !== null)
      this.mode =
        restored.mode === "agent" && this.launch.isAssistAvailable
          ? "agent"
          : "report";
  }

  /** Drop the reopened draft and start over from what this open brought. */
  discardDraft(): void {
    writeDraft(this.draftStorage(), this.accountId, this.draftKey, null);
    this.settleLaunch(null);
    this.statusMessage = null;
    this.isStatusError = false;
    this.isSendFailed = false;
    this.redraw();
  }

  private platform(): PlatformAdapter {
    return this.options.platform ?? getPlatform();
  }

  // A browser may refuse a page its storage, on the name itself or on each
  // read and write.

  private get accountId(): string {
    return this.options.accountId ?? "";
  }

  private draftStorage(): DraftStorage {
    return this.options.storage ?? pageStorage();
  }

  private readSticky(key: string): string | null {
    try {
      return (this.options.storage ?? localStorage).getItem(key);
    } catch {
      return null;
    }
  }

  private writeSticky(key: string, value: boolean): void {
    try {
      (this.options.storage ?? localStorage).setItem(
        key,
        value ? "true" : "false",
      );
    } catch {
      // Kept for this form alone.
    }
  }

  private redraw(): void {
    this.options.redraw?.();
  }

  /** The workspace the report collects from: the one the error that opened
   * it was about, else the one the form floats over; "" for none. */
  get reportWorkspaceAgentId(): string {
    return this.launch.errorWorkspaceAgentId || this.launch.workspaceAgentId;
  }

  /** The user's computer starts the agent. */
  get isAgentHelpOffered(): boolean {
    return this.platform().capabilities.hasComputer;
  }

  /** Whether a report can carry a workspace's logs and recent chats: the
   * user's computer collects both. */
  get isDiagnosticsCollected(): boolean {
    return this.platform().capabilities.hasComputer;
  }

  get isWorkspaceDiagnosticsOffered(): boolean {
    return this.reportWorkspaceAgentId !== "" && this.isDiagnosticsCollected;
  }

  /** An error's attached details say what happened on their own, so the
   * user's own words are an addition rather than a requirement. */
  get isDescriptionOptional(): boolean {
    return this.launch.errorDetails !== "";
  }

  /** Submitting starts an agent chat rather than sending a report. An
   * agent's own report is always a report, whatever the mode. */
  get isAgentHelp(): boolean {
    return this.mode === "agent" && !this.launch.isAgentReport;
  }

  /** On the form with nothing being sent, no failed send on screen, and
   * nothing written over what the launch filled in: the one state the page
   * may swap for a newly arrived report without losing what the user acted on. */
  get isAwaitingInput(): boolean {
    return (
      this.phase === "form" &&
      !this.isReportInFlight &&
      !this.isSendFailed &&
      this.description === this.launch.description
    );
  }

  close(): void {
    this.options.onClose?.();
  }

  /** Keep what the form holds for the next open on its machine, as the form
   * goes away: unless it was delivered, or holds nothing worth reopening. */
  retainDraft(): void {
    const draft = {
      launch: this.launch,
      description: this.description,
      mode: this.mode,
    };
    writeDraft(
      this.draftStorage(),
      this.accountId,
      this.draftKey,
      this.isDelivered || !hasDraftContent(draft) ? null : draft,
    );
  }

  /** The form may have been closed, and its draft kept, while what it held
   * was on its way: drop that draft too. */
  private markDelivered(): void {
    this.isDelivered = true;
    this.retainDraft();
  }

  setRemoteAccessAllowed(value: boolean): void {
    this.isRemoteAccessAllowed = value;
    this.writeSticky(STICKY_REMOTE_ACCESS_KEY, value);
  }

  setLogsIncluded(value: boolean): void {
    this.isLogsIncluded = value;
    this.writeSticky(STICKY_INCLUDE_LOGS_KEY, value);
  }

  setTranscriptIncluded(value: boolean): void {
    this.isTranscriptIncluded = value;
    this.writeSticky(STICKY_INCLUDE_TRANSCRIPT_KEY, value);
  }

  async copyReportId(): Promise<void> {
    if (this.sentEventId === null) return;
    try {
      await this.clipboardWrite(this.sentEventId);
    } catch {
      // The ID is on screen and quotable either way; no confirmation flash.
      return;
    }
    this.isReportIdCopied = true;
    if (this.copyFlashTimer !== null) clearTimeout(this.copyFlashTimer);
    this.copyFlashTimer = setTimeout(() => {
      this.copyFlashTimer = null;
      this.isReportIdCopied = false;
      this.redraw();
    }, COPY_FLASH_MS);
    this.redraw();
  }

  private clipboardWrite(text: string): Promise<void> {
    if (this.options.clipboardWrite) return this.options.clipboardWrite(text);
    const clipboard = navigator.clipboard;
    if (!clipboard) return Promise.reject(new Error("clipboard unavailable"));
    return clipboard.writeText(text);
  }

  /** Back to the form as a report, carrying the failed start with it. */
  backToReportFromError(): void {
    if (this.agentError !== null) {
      const failure = bugReportTextFor(this.agentError);
      this.launch = {
        ...this.launch,
        errorDetails: this.launch.errorDetails
          ? `${this.launch.errorDetails}\n\n${failure}`
          : failure,
      };
    }
    this.phase = "form";
    this.mode = "report";
    this.isSubmitBusy = false;
    this.redraw();
  }

  /** Try the same agent start again from its error. */
  async retryAgentHelp(): Promise<void> {
    if (this.isSubmitBusy) return;
    await this.submitAgentHelp(this.description.trim());
  }

  async submit(): Promise<void> {
    // A second click (or Enter) while a submission is already in flight must
    // not fire a duplicate request.
    if (this.isSubmitBusy) return;
    const description = this.description.trim();
    if (!description && !this.isDescriptionOptional) {
      this.statusMessage = "Please describe the problem first.";
      this.isStatusError = true;
      this.redraw();
      return;
    }
    if (this.isAgentHelp) {
      await this.submitAgentHelp(description);
      return;
    }
    await this.submitReport(description);
  }

  private async submitAgentHelp(description: string): Promise<void> {
    this.isSubmitBusy = true;
    this.phase = "agent_loading";
    this.redraw();
    const outcome = await startAssistChat(
      {
        workspaceAgentId: this.launch.workspaceAgentId,
        description: [description, this.launch.errorDetails]
          .filter((part) => part !== "")
          .join("\n\n"),
      },
      this.platform(),
    );
    this.isSubmitBusy = false;
    if (outcome.ok) {
      this.markDelivered();
      // The chat exists and its tab already auto-opened in the workspace.
      this.close();
    } else {
      this.phase = "agent_error";
      this.agentError = assistChatError(outcome);
      this.agentErrorReason = assistChatFailureReason(outcome);
    }
    this.redraw();
  }

  private async submitReport(description: string): Promise<void> {
    this.isSubmitBusy = true;
    this.isReportInFlight = true;
    this.isSendFailed = false;
    this.statusMessage = "Sending...";
    this.isStatusError = false;
    this.redraw();
    const isDiagnosticsCollected = this.isDiagnosticsCollected;
    const result = await this.platform().bugReports.file({
      description,
      remote_access: this.isRemoteAccessAllowed,
      workspace_agent_id: this.reportWorkspaceAgentId,
      include_logs: isDiagnosticsCollected && this.isLogsIncluded,
      include_transcript: isDiagnosticsCollected && this.isTranscriptIncluded,
      error_details: this.launch.errorDetails,
    });
    // An answer that is not a JSON object names neither an event nor a reason.
    const data = (
      result.body !== null &&
      typeof result.body === "object" &&
      !(result.body instanceof TextResponseBody)
        ? result.body
        : {}
    ) as { error?: string; event_id?: string | null };
    if (result.ok) {
      this.markDelivered();
      this.phase = "sent";
      this.sentEventId = data.event_id ?? null;
      this.statusMessage = null;
    } else if (result.status === 0) {
      // A platform that knows why nothing answered says so.
      this.statusMessage = data.error ?? "Network error sending the report.";
      this.isStatusError = true;
      this.isSendFailed = true;
    } else {
      this.statusMessage = data.error ?? "Could not send the report.";
      this.isStatusError = true;
      this.isSendFailed = true;
    }
    this.isSubmitBusy = false;
    this.isReportInFlight = false;
    this.redraw();
  }
}
