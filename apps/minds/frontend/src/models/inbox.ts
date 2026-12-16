// Inbox model: the pending-request queue + per-kind detail payloads + the
// grant/deny flow behind the request-review popup.
//
// A request for a third-party service (`predefined`, `custom-service`) has
// its dialog built here in the front end, from the machine's snapshot and
// catalog (`src/machine`), and approving it is a sequence of the owner's
// operations (`requestApproval.ts`). A request for a computer's own feature
// keeps the dialog the backend computes and the grant and deny routes it has.
//
// A client need not be able to approve everything it can read. One with no
// browser to sign in with connects a service by its typed credentials where
// the service takes any, and otherwise offers the denial alone. One with no
// computer can deny a request for a computer's own feature, and never
// approve it.
//
// A machine that keeps its requests records every verdict itself
// (`requests.resolveKept`) and tells no agent. For such a machine a denial of
// any kind is that one operation, the backend's grant route does the
// computer's part of an approval and leaves the verdict to this page, and
// this page sends the agent its notice. A verdict another client gave first
// closes the dialog and says which it was. A verdict whose answer never came
// back is read from the machine (`requests.listKept`): one the machine
// recorded stands, and the agent is told of it.
//
// Approve busy states (progress -> granted/denied / needs-manual-credentials /
// failed), fire-and-forget Deny, the file-sharing path validation (home
// expansion + within-roots), and the predefined dialog's wildcard-permission
// exclusivity live here.
//
// ONE request per open, and answering it closes: the page is opened on the
// request the reader picked -- a "Waiting on you" row, an in-chat card -- so
// the review they asked for is over when that request has a verdict, and
// swapping the next pending one in under the click that finished it would
// answer a question nobody had asked yet. The list they picked from is where
// closing takes them (see returnToSettingsAfterRequest).

import type { ErrorRemedy } from "../generated/ui";
import { findScope } from "../machine/catalogReading";
import { GITHUB_APP_SIGN_IN_METHOD, isGithubAppAccount, isGithubAppOffered } from "../machine/githubApp";
import {
  baseApiUrlForDomain,
  buildCustomServiceDialog,
  customServiceConnect,
  customServiceName,
  existingCustomService,
  isCustomServiceUnconnectable,
  readCustomServicePayload,
} from "../machine/customServiceDialog";
import {
  buildPredefinedDialog,
  isPredefinedDialogUnanswerable,
  readPredefinedPayload,
} from "../machine/predefinedDialog";
import type {
  CustomServicePermissionDetail,
  FolderSyncConflict,
  ManualCredentialsPrompt,
  PermissionAccountChoice,
  PredefinedPermissionDetail,
  RequestedProxy,
  UnknownScopeDetail,
} from "../machine/views";
import { isCoveredByWildcard, permissionsLeftWithout } from "../machine/wildcardPermission";
import {
  APPROVE_REQUEST,
  CANCEL_SIGN_IN,
  DENIAL_NOT_RECORDED_TITLE,
  DENIED_ELSEWHERE_ACCOUNT_CONNECTED_NOTICE,
  DENY_REQUEST,
  REGISTRATION_NOT_REMOVED_TITLE,
  RESOLVE_REQUEST,
  agentNotToldNotice,
  alreadyResolvedNotice,
  computerRequestDeniedMessage,
  customServiceDeniedCannotSetUpMessage,
  customServiceDeniedMessage,
  customServiceDeniedNeedsBrowserSignInMessage,
  deniedElsewhereGrantedHereNotice,
  machineFailure,
  predefinedDeniedCannotSetUpMessage,
  predefinedDeniedMessage,
  predefinedDeniedNeedsBrowserSignInMessage,
  removeRegistrationAction,
  requestAnsweredMessage,
  resolutionNotice,
  resolutionNoticeFrom,
  withGrantOnThisComputer,
} from "../machine/wording";
import type { ClosedRequestNotice, FailedAction, MachineFailure } from "../machine/wording";
import type { PlatformAdapter } from "../platform/adapter";
import { getPlatform } from "../platform/current";
import type {
  CredentialsCheckAnswer,
  PermissionRequest,
  RequestVerdictWord,
} from "../platform/machine/operations";
import { refusalCodeOf } from "../platform/machine/sender";
import { isReadableAnswer } from "../platform/result";
import type { RequestResult } from "../platform/result";
import {
  BrowserImportModel,
  isBrowserImportOfferDue,
  markBrowserImportOffered,
} from "./browserImport";
import type { ErrorDialogQueue } from "./errorDialog";
import { errorDialogs } from "./errorDialog";
import type { RequestOutcome, UserFacingError } from "./errors";
import {
  errorFromSentenceResponse,
  fallbackErrorSentence,
  isRequestResolvedFromBody,
  remedyFromBody,
} from "./errors";
import {
  approveCustomServiceRequest,
  approvePredefinedRequest,
  newApprovalProgress,
  verdictAlreadyGiven,
} from "./requestApproval";
import type { ApprovalContext, ApprovalOutcome, ApprovalProgress, UnconfirmedVerdict } from "./requestApproval";
import { forgetWarmedRequestDetails, readWarmedRequestDetail } from "./requestDetailPrefetch";
import { UnreadableRequestError, loadRequestMaterial } from "./requestMaterial";
import type { RequestMaterial } from "./requestMaterial";
import { tellAgent } from "./requestNotice";
import type { AgentTold } from "./requestNotice";

export type {
  CustomServicePermissionDetail,
  ManualCredentialsPrompt,
  PermissionAccountChoice,
  PredefinedPermissionDetail,
  RequestedProxy,
  UnknownScopeDetail,
};

export interface InboxCard {
  id: string;
  ws_name: string;
  accent: string;
  /** The WORKSPACE the request belongs to, not the sibling agent that filed
   * it. Empty when it could not be resolved. */
  workspace_agent_id: string;
  /** Why this computer cannot answer the request, when it cannot: the dialog
   * shows it in place of sending an Approve or a Deny the backend would
   * refuse. Null for a request it can answer. */
  refusal_notice: { message: string; detail: string; remedy: ErrorRemedy | null } | null;
}

export interface WorkspaceVerbChoice {
  permission: string;
  display_name: string;
  description: string;
  is_targeted: boolean;
}

export interface FileSharingPermissionDetail {
  kind: "file_sharing";
  request_id: string;
  agent_id: string;
  ws_name: string;
  rationale: string;
  file_path: string;
  access: string;
  access_human_label: string;
  allowed_roots: string[];
  home_dir: string;
  /** Whether this build can keep a shared folder synced at all; the dialog
   * offers no sync option otherwise. */
  is_sync_supported: boolean;
  /** Whether the agent asked for a synchronized copy alongside the access. */
  is_sync_requested: boolean;
  /** The clash rule the agent asked for (or the default). */
  sync_conflict: FolderSyncConflict;
  /** Why the requested path cannot be synced; empty when it can. */
  sync_unavailable_reason: string;
  /** False on a desktop with no device id, which can share only the path
   * the agent asked for: Approve waits while the path is edited. */
  is_edited_path_shareable: boolean;
}

export interface WorkspacePermissionDetail {
  kind: "workspace";
  request_id: string;
  agent_id: string;
  ws_name: string;
  rationale: string;
  verbs: WorkspaceVerbChoice[];
  checked_permissions: string[];
  target_workspace_id: string | null;
  target_workspace_name: string | null;
  show_target_choice: boolean;
}

export interface AccountsPermissionDetail {
  kind: "accounts";
  request_id: string;
  agent_id: string;
  ws_name: string;
  rationale: string;
}

export interface RemoteExecutionPermissionDetail {
  kind: "remote_execution";
  request_id: string;
  agent_id: string;
  ws_name: string;
  rationale: string;
  /** This computer's hostname: the dialog names where the commands would run. */
  device_hostname: string;
  /** The one program the grant would admit (a bare name or a `~`-rooted or
   * absolute path), or null for any command. */
  program: string | null;
  /** Where the program resolves on this computer right now, or null when it
   * resolves to nothing yet; always null for an any-command request. */
  resolved_program_path: string | null;
  /** Whether the program is a shell, runtime, or package runner, which can
   * run anything and so earns the any-command warning. */
  is_program_interpreter: boolean;
  /** Whether this device's master switch (Settings > This computer) is on;
   * off, the dialog offers no Approve and points at the switch. */
  is_setting_enabled: boolean;
  /** Whether the asking workspace is shared, as far as this device can tell;
   * a warning, never a refusal. */
  is_workspace_shared: boolean;
}

export interface UnsupportedDetail {
  kind: "unsupported";
  message: string;
}

export interface UnavailableDetail {
  kind: "unavailable";
  message: string;
}

/** A request for a third-party service whose machine could not be read, so
 * its dialog cannot be built: the reason, with the reading to try again. */
export interface MachineUnreadableDetail {
  kind: "machine_unreadable";
  error: UserFacingError;
  remedy: ErrorRemedy | null;
  /** Whether the notice offers a bug report: not when the fix is the user's own. */
  isReportable: boolean;
}

/** A request whose read failed without its machine saying that it is gone.
 * Nothing is known of it, so it can be read again and cannot be denied. */
export interface RequestUnreadDetail {
  kind: "request_unread";
  error: UserFacingError;
}

/** A request for a feature of a computer that is not the one the dialog is
 * drawn on: this client can deny it, and only a computer it is for can
 * approve it. */
export interface OtherComputerDetail {
  kind: "other_computer";
  rationale: string;
  /** The computers the request names; none for one addressed to every
   * computer, or to none in particular. */
  device_ids: string[];
  /** Whether the dialog is drawn on a client with no computer, to which no
   * such request is ever addressed. */
  is_client_without_computer: boolean;
}

export type InboxDetail =
  | PredefinedPermissionDetail
  | FileSharingPermissionDetail
  | WorkspacePermissionDetail
  | AccountsPermissionDetail
  | CustomServicePermissionDetail
  | RemoteExecutionPermissionDetail
  | UnknownScopeDetail
  | UnsupportedDetail
  | UnavailableDetail
  | MachineUnreadableDetail
  | RequestUnreadDetail
  | OtherComputerDetail;

export interface GrantResponse {
  outcome: "GRANTED" | "DENIED" | "FAILED" | string;
  message?: string;
  /** A FAILED approval's technical account, behind See details. */
  detail?: string;
  /** The button a FAILED approval's message asks for. */
  remedy?: ErrorRemedy;
}

/** What failed, for the fallback sentence of an Approve refused with no
 * sentence of its own. */
const APPROVE_WHAT_FAILED = "Imbue Studio couldn't answer this request";

/** Expand a leading `~` / `~/` to the home dir (port of the legacy dialog JS;
 * `~user` stays unchanged so the roots check rejects it, matching the server). */
export function expandSharePathHome(value: string, homeDir: string): string {
  if (!homeDir) return value;
  if (value === "~" || value.startsWith("~/")) return homeDir + value.slice(1);
  return value;
}

/** The inverse, for display: a path under the home directory reads as `~/...`. */
export function collapseSharePathHome(value: string, homeDir: string): string {
  if (!homeDir) return value;
  if (value === homeDir) return "~";
  if (value.startsWith(homeDir + "/")) return "~" + value.slice(homeDir.length);
  return value;
}

/** Case-insensitive, purely lexical at-or-beneath check mirroring the server. */
export function isSharePathWithinRoots(
  value: string,
  roots: readonly string[],
): boolean {
  if (!value) return false;
  const lower = value.toLowerCase();
  return roots.some((root) => {
    const normalized = String(root).replace(/\/+$/, "").toLowerCase() || "/";
    return lower === normalized || lower.startsWith(normalized + "/");
  });
}

/** The permissions a predefined grant actually submits. The wildcard is
 * submitted alone: the specific ones keep their own state under it, so that
 * unticking it restores the earlier selection, and that state stays off the
 * wire. Enforced here, at the only place the set leaves the client, so no
 * click order (and no server-seeded set) can defeat it. */
export function submittedPermissions(
  checked: ReadonlySet<string>,
  wildcardPermission: string,
): string[] {
  if (wildcardPermission !== "" && checked.has(wildcardPermission))
    return [wildcardPermission];
  return [...checked];
}

export type RequestVerdict = "granted" | "denied";

const VERDICT_BY_WORD: Readonly<Record<RequestVerdictWord, RequestVerdict>> = {
  GRANTED: "granted",
  DENIED: "denied",
};

/** A request that is still pending, as its material carries it. */
type PendingMaterial = Exclude<RequestMaterial, { kind: "UNAVAILABLE" }>;

export interface ResolvedRequest {
  requestId: string;
  /** The agent that asked, or null for the detail kinds that name none. */
  agentId: string | null;
  verdict: RequestVerdict;
}

/** Shortest gap between two attempts at the pending list once one has failed.
 * The page reconciles from the requests store on every redraw, and a failed
 * load makes itself reconcilable again (there is nothing to say the set was
 * handled), so without a floor the two close a loop: a machine whose gateway
 * is down would be asked for its list as fast as the window redraws. */
const LIST_RETRY_MS = 3000;
const ONCE_USE_LIMIT = 1;

export interface InboxModelOptions {
  /** Where the page's requests are sent; the running app's platform unless a test hands its own. */
  platform?: PlatformAdapter;
  /** The workspace a pending request belongs to, as the app's own state knows
   * it, so a request can be read before the pending list has answered. Null
   * for a request it does not know. */
  workspaceIdOf?: (requestId: string) => string | null;
  /** The workspace the page was opened over, or null when it was opened over
   * none. A request that neither the app's state nor the pending list places
   * is asked of this workspace's machine, which says whether the request is
   * gone or the machine could not be asked. */
  openedOverWorkspaceId?: () => string | null;
  /** Injected in tests; defaults to Date.now. */
  nowMs?: () => number;
  /** Called when the request under review turns out to be gone -- resolved in
   * another window, or withdrawn by the agent -- so the list it was in can drop
   * it without waiting for its own read. No verdict: this page did not give
   * one, and nothing downstream should be told there was one. */
  onGone?: (requestId: string) => void;
  /** Called when the request under review has a verdict (or is gone), or the
   * user closes a request the page can't show, so the page should dismiss.
   * Fires at most once. */
  onClose?: () => void;
  /** Called the moment a request gets a verdict, before the page closes. */
  onResolved?: (resolved: ResolvedRequest) => void;
  /** Called when a denial announced through `onResolved` turned out not to be
   * recorded, so the request is still pending and the list it was dropped
   * from should be read again. */
  onDenialNotRecorded?: (requestId: string) => void;
  /** Called when an approval changed what the workspace's Permissions show
   * and this page gave the request no verdict: this computer's grant was
   * written and the machine did not record the approval, or an account was
   * connected for a request another client had denied. The pending set does
   * not change for it, so the pane the page was opened over has nothing else
   * to read again for. */
  onPermissionsChangedWithoutVerdict?: () => void;
  /** Where what is said once a request's dialog has closed is raised. */
  errorDialogs?: Pick<ErrorDialogQueue, "show">;
  /** Injected in tests; defaults to m.redraw (loaded lazily to keep the model DOM-free). */
  redraw?: () => void;
}

/** A pending request as the popup's eyebrow and its verdict's bookkeeping read it. */
function cardOf(request: PermissionRequest): InboxCard {
  return {
    id: request.request_id,
    ws_name: request.workspace_name,
    accent: request.workspace_accent,
    workspace_agent_id: request.workspace_id,
    refusal_notice:
      request.refusal_notice === null
        ? null
        : {
            message: request.refusal_notice.message,
            detail: request.refusal_notice.detail,
            // A remedy this build does not know offers no button.
            remedy: remedyFromBody({ remedy: request.refusal_notice.remedy }),
          },
  };
}

/** Whether the "Add account" sentinel is the only choice the dialog offers
 * (`buildAccountChoices` always appends that one, so the raw choice list is
 * never empty and its length says nothing). Not the same as no choice being
 * `is_stored`: an account the agent asked for that is not connected here is
 * offered as a choice of its own without being stored. */
export function isOnlyNewAccountOffered(detail: PredefinedPermissionDetail): boolean {
  return detail.account_choices.every((choice) => choice.value === detail.new_account_value);
}

/** What the pending set and the lapsed requests come to, as one text to
 * compare: a change of either is a change to reconcile. */
function pendingKeyOf(requestIds: readonly string[], lapsedIds: readonly string[]): string {
  return lapsedIds.length === 0 ? requestIds.join(",") : `${requestIds.join(",")}|${lapsedIds.join(",")}`;
}

export class InboxModel {
  cards: InboxCard[] = [];
  /** True once a list load ATTEMPT finished (even a failed one). */
  isListLoaded = false;
  /** User-visible reason the last list load failed; null when it succeeded. */
  listErrorMessage: string | null = null;
  selectedId: string | null = null;
  detail: InboxDetail | null = null;
  isDetailLoading = false;
  isApproveBusy = false;
  isProgressShown = false;
  /** Why the last Approve did not go through; null while none failed. */
  approvalError: UserFacingError | null = null;
  /** The button that error asks for, when the app can run its fix. */
  approvalRemedy: ErrorRemedy | null = null;
  /** Whether that error offers a bug report: not for a request someone else
   * already answered, which is no failure. */
  isApprovalErrorReportable = true;
  /** Set when the request on screen has a verdict while its failed approval is
   * still being read: the reason stays up with a Close, and the answer buttons
   * go, since nothing can answer it any more. */
  isRequestGone = false;
  /** Prompt returned by the last Approve; it replaces the detail's own copy so
   * the form explains what went wrong with the attempt. ``isRejection`` says
   * whether that attempt carried credentials: a custom service's form first
   * arrives the same way, in answer to an Approve that had nothing to send,
   * and that is no failure. */
  manualCredentialsFeedback: { prompt: ManualCredentialsPrompt; isRejection: boolean; details: string } | null =
    null;
  /** Set when an approval comes back unresolved, so the view scrolls the notice
   * the user has to read into view -- it can be a scroll away from the buttons
   * they just clicked. Consumed once, by whichever notice rendered. */
  private isFailureScrollPending = false;
  /** What the user typed into the credential form, keyed by parameter name. */
  manualCredentialValues: Record<string, string> = {};
  /** Name for the new account the manually-entered credentials belong to. */
  manualAccountName = "";
  /** Whether the user chose to type credentials in rather than sign in
   * through the browser, on a service that offers both. The sign-in is the
   * default; this only counts while `isManualCredentialEntryOffered()`. */
  isManualCredentialEntryChosen = false;
  /** Whether the user chose, in the dialog's Advanced section, to sign in to
   * GitHub through the GitHub app or with a created token. Null until they
   * choose, which leaves it to how the selected account is held; this only
   * counts while `isGithubAppOffered()`. */
  private isGithubAppChosen: boolean | null = null;
  /** Ids whose deny POST is in flight, so a re-selection never lands back on one. */
  denyingIds = new Set<string>();
  /** Whether the check of the selected request's stored accounts is still
   * running. The dialog is drawn before it answers, with each account offered
   * as it is. */
  isAccountCheckRunning = false;
  /** Whether a browser sign-in is running, which the page offers to cancel.
   * It runs for the approval that started it, whichever request the page
   * has been pointed at since. */
  isSignInRunning = false;
  /** The workspace the running sign-in is for, which is the one to cancel it on. */
  private signInWorkspaceId: string | null = null;

  /** What the selected request's dialog was drawn from. */
  private material: RequestMaterial | null = null;
  /** What the check of the selected request's accounts said, once it answered. */
  private accountCheck: CredentialsCheckAnswer | null = null;
  /** What the steps of the selected request's approval came to so far. */
  private approvalProgress: ApprovalProgress | null = null;
  /** The number of requests the approval last started grants for, or null for
   * a grant that stands. Each click that starts an approval says which. */
  private approvalUseLimit: number | null = null;
  /** The verdict the selected request's last approval sent the machine that
   * keeps it, when nothing came back to say what became of it. */
  private unconfirmedVerdict: UnconfirmedVerdict | null = null;

  // Per-detail editable state (lives here so views stay stateless).
  checkedPermissions = new Set<string>();
  selectedAccount = "";
  filePathValue = "";
  /** Whether the file-sharing dialog will also keep the granted folder synced. */
  isSharePathSynced = false;
  sharePathSyncConflict: FolderSyncConflict = "NEWER";
  targetScope: "selected" | "all" = "selected";
  /** Whether the predefined dialog shows its full editor instead of the summary. */
  isPermissionEditorShown = false;
  /** Whether Approve also proxies the service through this computer. Only
   * read for a request that asks for it. */
  isProxyOn = false;

  /** The one-time "import your Chrome sign-ins" offer: up between an Approve
   * click that is about to open latchkey's own browser and the approval itself. */
  isBrowserImportOfferOpen = false;
  /** The import the offer runs, with its busy state and outcome. */
  readonly browserImport: BrowserImportModel;
  /** Whether the offer question is settled for this page -- made just now,
   * made some earlier time, or unanswerable -- so Approve stops asking. */
  private isBrowserImportOfferSettled = false;
  /** The request the open offer stands in for, so an answer given after the
   * popup was re-pointed at another request approves nothing. */
  private browserImportOfferRequestId: string | null = null;

  /** Whether a list load is in flight, so a reconciliation that lands while
   * one is running joins it rather than starting a second. */
  private isListLoading = false;
  /** Earliest the list may be asked for again after a failure. */
  private nextListRetryAtMs = 0;
  /** The paced retry after a failure, so the spinner beside the error notice
   * is honest without a redraw to drive it -- and cancelled with the page, so a
   * closed one stops asking. */
  private listRetryTimer: ReturnType<typeof setTimeout> | null = null;

  private readonly options: InboxModelOptions;
  private readonly platform: PlatformAdapter;
  private readonly errorDialogs: Pick<ErrorDialogQueue, "show">;
  /** The pending set this model has already reflected, or null for "none yet".
   * Null rather than "" so an empty pending set is still a change worth
   * reacting to (it is exactly the set that closes the popup). */
  private lastPendingKey: string | null = null;

  constructor(options: InboxModelOptions = {}) {
    this.options = options;
    this.platform = options.platform ?? getPlatform();
    this.errorDialogs = options.errorDialogs ?? errorDialogs;
    this.browserImport = new BrowserImportModel(this.platform, () => this.redraw());
  }

  private redraw(): void {
    this.options.redraw?.();
  }

  private nowMs(): number {
    return (this.options.nowMs ?? Date.now)();
  }

  /** How a failed operation reads in the client this page is drawn in. */
  private failureOf(action: FailedAction, outcome: RequestOutcome): MachineFailure {
    return machineFailure(action, outcome, this.platform.workspace.routes.gettingCurrent);
  }

  /** Whether the page is gone. A read that was under way when it went still
   * answers, and must not have a browser made ready for a dialog nobody sees. */
  private isDisposed = false;

  /** Stop the retry timer, and give up the browser made ready for a sign-in
   * nobody asked for. Called when the page closes and when it is torn down,
   * so neither outlives the page that wanted it. */
  dispose(): void {
    this.isDisposed = true;
    this.giveUpPreparedSignIn();
    if (this.listRetryTimer === null) return;
    clearTimeout(this.listRetryTimer);
    this.listRetryTimer = null;
  }

  private giveUpPreparedSignIn(): void {
    // A session that names no service is one no sign-in was asked of.
    const session = this.platform.machine.credentials.signInSession();
    if (session !== null && session.service === null) session.cancel();
  }

  /** Whether the page has already been told to dismiss. The same resolution
   * arrives twice -- once from the grant/deny that made it, and again from the
   * pending-set reconciliation that the same verdict triggers -- and the second
   * one would navigate a page that is already on its way out. */
  private isClosed = false;

  /** Dismiss the page: after a verdict, or from the Close a failure that ended
   * the request, or a request the page can't show, offers. */
  close(): void {
    if (this.isClosed) return;
    this.isClosed = true;
    this.dispose();
    this.options.onClose?.();
  }

  /** Announce a verdict, naming the workspace the resolved request belongs to.
   *
   * Read from the CARD for `requestId`, never from the live `detail`: an
   * approval can await a browser sign-in, and anything that re-selects the
   * popup meanwhile (a second entry point picking another request) swaps
   * `detail` out from under it. Attributing the verdict to whatever was on
   * screen would post one workspace's request id into another's page. */
  private announceResolved(requestId: string, verdict: RequestVerdict): void {
    // A resolution can change what any pending request is offered (an account
    // just signed in is one the next dialog can pick), so the warms are spent
    // rather than trusted: the next open fetches afresh.
    forgetWarmedRequestDetails();
    this.options.onResolved?.({
      requestId,
      agentId: this.workspaceAgentIdOf(requestId),
      verdict,
    });
  }

  /** The workspace a request belongs to, read from its card; null when the
   * request has no card or its workspace could not be resolved. */
  workspaceAgentIdOf(requestId: string | null): string | null {
    const card =
      requestId === null
        ? null
        : (this.cards.find((entry) => entry.id === requestId) ?? null);
    return card !== null && card.workspace_agent_id !== ""
      ? card.workspace_agent_id
      : null;
  }

  async loadList(): Promise<void> {
    // One at a time. Every redraw reconciles, so without this a slow list would
    // have a second attempt started on top of it before the first came back.
    if (this.isListLoading) return;
    this.isListLoading = true;
    try {
      const result = await this.platform.machine.requests.list();
      if (!result.ok) {
        this.markListLoadFailed();
        return;
      }
      this.cards = result.body.requests.map(cardOf);
    } finally {
      this.isListLoading = false;
    }
    this.listErrorMessage = null;
    this.isListLoaded = true;
    // Prune deny markers for cards the server has dropped.
    this.denyingIds = new Set(
      [...this.denyingIds].filter((id) =>
        this.cards.some((card) => card.id === id),
      ),
    );
    this.redraw();
  }

  private markListLoadFailed(): void {
    this.listErrorMessage = "Imbue Studio couldn't load your requests.";
    // The attempt completed: the popup's live-refresh gate (isListLoaded)
    // must open so the store-driven reconciliation keeps running...
    this.isListLoaded = true;
    // ...and the pending-set key must be forgotten so that reconciliation
    // actually retries the load instead of seeing an unchanged set.
    this.lastPendingKey = null;
    // Paced, and driven by its own timer rather than by the redraw this
    // failure is about to cause: reconciling is what asks for the list, and a
    // failure that makes itself reconcilable again would otherwise ask for it
    // once per redraw for as long as the machine stayed down.
    this.nextListRetryAtMs = this.nowMs() + LIST_RETRY_MS;
    if (this.listRetryTimer === null && !this.isClosed) {
      this.listRetryTimer = setTimeout(() => {
        this.listRetryTimer = null;
        void this.loadList();
      }, LIST_RETRY_MS);
    }
    this.redraw();
  }

  async select(id: string): Promise<void> {
    if (this.denyingIds.has(id)) return;
    this.selectedId = id;
    this.isDetailLoading = true;
    this.approvalError = null;
    this.approvalRemedy = null;
    this.isApprovalErrorReportable = true;
    this.isRequestGone = false;
    this.manualCredentialsFeedback = null;
    this.isFailureScrollPending = false;
    this.manualCredentialValues = {};
    this.manualAccountName = "";
    this.isManualCredentialEntryChosen = false;
    this.isGithubAppChosen = null;
    this.isProgressShown = false;
    this.isAccountCheckRunning = false;
    this.material = null;
    this.accountCheck = null;
    this.approvalProgress = null;
    this.unconfirmedVerdict = null;
    this.redraw();
    // Warmed on the way in (pointing at a "Waiting on you" row starts the
    // read), so the common open spends a wait that has already happened.
    const warmed = readWarmedRequestDetail(id);
    if (warmed !== null) {
      const material = await warmed;
      // A warm that failed says nothing about why; fall through and let the
      // real read below report for itself.
      if (material !== null) {
        if (this.selectedId === id) this.showMaterial(material);
        return;
      }
    }
    await this.fetchDetail(id);
  }

  /** Read the selected request again, for a dialog whose answer depends on
   * something the user may have just changed elsewhere. */
  async reloadDetail(): Promise<void> {
    const id = this.selectedId;
    if (id === null) return;
    this.isDetailLoading = true;
    this.redraw();
    await this.fetchDetail(id);
  }

  /** The workspace a request belongs to: what the app's own state says, else
   * what the pending list says, which is waited for when it has not answered,
   * else the workspace the page was opened over. */
  private async workspaceIdFor(id: string): Promise<string | null> {
    const known = this.options.workspaceIdOf?.(id) ?? this.workspaceAgentIdOf(id);
    if (known !== null) return known;
    if (!this.isListLoaded) await this.loadList();
    return this.workspaceAgentIdOf(id) ?? this.options.openedOverWorkspaceId?.() ?? null;
  }

  /** Read one request and show it, or the unavailable placeholder when it
   * cannot be answered any more, or that it could not be read when its read
   * failed any other way. */
  private async fetchDetail(id: string): Promise<void> {
    const workspaceId = await this.workspaceIdFor(id);
    let material: RequestMaterial;
    try {
      // A request no workspace is known for, on a page opened over none, is a
      // stale link, which says so instead of asking for anything.
      material =
        workspaceId === null
          ? { kind: "UNAVAILABLE", message: "It may have expired, or it was opened from an old link." }
          : await loadRequestMaterial(this.platform, workspaceId, id);
    } catch (error) {
      if (!(error instanceof UnreadableRequestError)) throw error;
      if (this.selectedId === id) this.showRequestUnread(error.failure);
      return;
    }
    if (this.selectedId !== id) return;
    this.showMaterial(material);
  }

  private showRequestUnread(failure: MachineFailure): void {
    this.isDetailLoading = false;
    this.material = null;
    this.accountCheck = null;
    // A check of the dialog before answers for material that is gone.
    this.isAccountCheckRunning = false;
    this.approvalProgress = null;
    const detail: InboxDetail = {
      kind: "request_unread",
      error: failure.error,
    };
    this.detail = detail;
    this.seedEditableStateFromDetail(detail);
    this.prepareOrGiveUpSignIn(null);
    this.redraw();
  }

  private showMaterial(material: RequestMaterial): void {
    this.isDetailLoading = false;
    this.material = material;
    this.accountCheck = null;
    const detail = this.detailFrom(material);
    this.detail = detail;
    this.seedEditableStateFromDetail(detail);
    if (material.kind === "THIRD_PARTY") {
      this.approvalProgress = newApprovalProgress(material.state);
      if (detail.kind === "predefined") void this.checkAccounts(material.request, detail);
    }
    this.prepareOrGiveUpSignIn(material.kind === "THIRD_PARTY" ? material.request : null);
    this.redraw();
  }

  /** Say that a sign-in is likely to follow, for a dialog whose Approve runs
   * one: a platform whose browser takes time to make ready starts on it while
   * the request is read. A dialog whose Approve runs none gives up the browser
   * made ready for the dialog before it. */
  private prepareOrGiveUpSignIn(request: PermissionRequest | null): void {
    if (this.isDisposed) return;
    if (request !== null && this.isBrowserSignInPending()) {
      this.platform.machine.credentials.prepareSignIn(request.workspace_id);
      return;
    }
    // The check may yet say the selected account does not work, and a browser
    // given up before it answers would be made ready a second time.
    if (!this.isAccountCheckRunning) this.giveUpPreparedSignIn();
  }

  private detailFrom(material: RequestMaterial): InboxDetail {
    switch (material.kind) {
      case "UNAVAILABLE":
        return { kind: "unavailable", message: material.message };
      case "MACHINE_UNREADABLE":
        return {
          kind: "machine_unreadable",
          error: material.failure.error,
          remedy: material.failure.remedy,
          isReportable: material.failure.isReportable,
        };
      case "COMPUTER":
        if (material.otherDeviceIds !== null)
          return {
            kind: "other_computer",
            rationale: material.request.rationale,
            device_ids: [...material.otherDeviceIds],
            is_client_without_computer: material.isClientWithoutComputer,
          };
        // The backend computes the dialog of each kind that concerns a
        // computer; a request with none is one no handler owns.
        return material.detail === null
          ? { kind: "unsupported", message: "Unsupported request type" }
          : (material.detail as unknown as InboxDetail);
      case "THIRD_PARTY": {
        const { request, state, thisComputer } = material;
        const hasBrowserSignIn = this.platform.capabilities.hasServiceSignIn;
        return request.kind === "predefined"
          ? buildPredefinedDialog(
              request,
              state.snapshot,
              state.catalog,
              thisComputer,
              this.accountCheck,
              hasBrowserSignIn,
            )
          : buildCustomServiceDialog(request, state.snapshot, state.catalog, thisComputer, hasBrowserSignIn);
      }
    }
  }

  /** Ask the machine, over the network, whether the stored accounts of the
   * request's service still work, while the dialog is already up. When it
   * answers, an account that does not work gains its hint, and Approve signs
   * it in again first. Until then Approve is held for a stored account
   * (`isApproveAllowed`). */
  private async checkAccounts(request: PermissionRequest, detail: PredefinedPermissionDetail): Promise<void> {
    if (!detail.account_choices.some((choice) => choice.is_stored)) return;
    this.isAccountCheckRunning = true;
    const checked = await this.platform.machine.credentials.check(request.workspace_id, {
      service: detail.service_name,
    });
    const material = this.material;
    if (material === null || material.kind !== "THIRD_PARTY" || material.request !== request) return;
    this.isAccountCheckRunning = false;
    // A check that did not answer leaves each account as the snapshot showed it.
    if (checked.ok) {
      this.accountCheck = checked.body;
      // The dialog is drawn again from the same request: what the user has
      // ticked and picked since is theirs, and stays.
      this.detail = this.detailFrom(material);
    }
    this.prepareOrGiveUpSignIn(request);
    this.redraw();
  }

  private seedEditableStateFromDetail(detail: InboxDetail): void {
    this.checkedPermissions = new Set();
    this.selectedAccount = "";
    this.filePathValue = "";
    this.isSharePathSynced = false;
    this.sharePathSyncConflict = "NEWER";
    this.targetScope = "selected";
    // Each request is reviewed from its summary; only this user's Adjust
    // click opens the editor, and never for the request that follows.
    this.isPermissionEditorShown = false;
    this.isProxyOn = false;
    if (detail.kind === "predefined") {
      this.checkedPermissions = new Set(detail.checked_permissions);
      this.selectedAccount = detail.selected_account_value;
      // On because the agent asked; the user can still switch it off.
      this.isProxyOn = detail.proxy !== null;
    } else if (detail.kind === "custom_service") {
      this.isProxyOn = detail.proxy !== null;
    } else if (detail.kind === "workspace") {
      this.checkedPermissions = new Set(detail.checked_permissions);
      this.targetScope = detail.show_target_choice ? "selected" : "all";
    } else if (detail.kind === "file_sharing") {
      this.filePathValue = detail.file_path;
      this.checkedPermissions = new Set(["file-sharing"]);
      // The switch starts where the agent asked, unless the folder cannot be
      // synced at all -- a switch that is on and greyed out would promise a
      // copy Approve then refuses to make.
      this.isSharePathSynced =
        detail.is_sync_supported && detail.is_sync_requested && detail.sync_unavailable_reason === "";
      this.sharePathSyncConflict = detail.sync_conflict;
    } else if (detail.kind === "accounts") {
      this.checkedPermissions = new Set(["accounts"]);
    } else if (detail.kind === "remote_execution") {
      this.checkedPermissions = new Set(["remote-execution"]);
    } else {
      // Unavailable/unsupported/unknown-scope details have no editable state.
    }
  }

  /** The account currently picked, when the detail offers a choice. */
  selectedAccountChoice(): PermissionAccountChoice | null {
    const detail = this.detail;
    if (detail === null || detail.kind !== "predefined") return null;
    return detail.account_choices.find((choice) => choice.value === this.selectedAccount) ?? null;
  }

  /** Whether the selected account has to establish credentials, and the
   * detail carries a form to type them into. */
  private hasManualCredentialsFormForSelection(): boolean {
    const detail = this.detail;
    if (detail === null || detail.kind !== "predefined" || detail.manual_credentials === null) return false;
    return this.selectedAccountChoice()?.is_credential_setup_needed ?? false;
  }

  /** Whether the dialog lets the user pick between signing in through the
   * browser and typing credentials in: the service does both, and the selected
   * account needs one or the other. */
  isManualCredentialEntryOffered(): boolean {
    const detail = this.detail;
    if (detail === null || detail.kind !== "predefined" || !detail.is_browser_auth_supported) return false;
    return this.hasManualCredentialsFormForSelection();
  }

  /** Switch from the browser sign-in to typing credentials in. A sign-in
   * that failed is an attempt now abandoned, so its notice goes. */
  chooseManualCredentialEntry(): void {
    this.isManualCredentialEntryChosen = true;
    this.approvalError = null;
    this.approvalRemedy = null;
    this.redraw();
  }

  /** Back to the browser sign-in. What the form was reporting -- a rejection,
   * or a failure of the approval it carried -- is for an attempt that is now
   * abandoned, so the form opens on its instruction again if the user comes
   * back; what they typed is kept. */
  chooseBrowserSignIn(): void {
    this.isManualCredentialEntryChosen = false;
    this.manualCredentialsFeedback = null;
    this.approvalError = null;
    this.approvalRemedy = null;
    this.redraw();
  }

  /** Whether the dialog offers the GitHub app as the way to sign in: the
   * request is for GitHub, and Approve is about to run a browser sign-in. */
  isGithubAppOffered(): boolean {
    const detail = this.detail;
    if (detail === null || detail.kind !== "predefined") return false;
    return isGithubAppOffered(detail.service_name, this.platform.capabilities) && this.isBrowserSignInPending();
  }

  /** Whether the sign-in Approve is about to run authorizes the GitHub app.
   * Creating a token is the default. An account the machine holds through the
   * app is signed in to through it again, so that signing in again does not
   * widen what the account's credential reaches, until the user says otherwise. */
  isGithubAppSignInPending(): boolean {
    if (!this.isGithubAppOffered()) return false;
    if (this.isGithubAppChosen !== null) return this.isGithubAppChosen;
    const material = this.material;
    if (material === null || material.kind !== "THIRD_PARTY") return false;
    const snapshot = (this.approvalProgress?.state ?? material.state).snapshot;
    return isGithubAppAccount(snapshot, this.selectedAccount);
  }

  /** Sign in through the GitHub app, or back to a created token. A sign-in
   * that failed is an attempt now abandoned, so its notice goes. */
  chooseGithubApp(isChosen: boolean): void {
    this.isGithubAppChosen = isChosen;
    this.approvalError = null;
    this.approvalRemedy = null;
    this.redraw();
  }

  /** The credential form to render, if the selected account needs one. It is
   * part of the detail, so it shows up front rather than after a first Approve
   * -- unless the service can also sign in through a browser, which is the
   * default and keeps the form behind the user's choice to type instead. */
  manualCredentialsPrompt(): ManualCredentialsPrompt | null {
    const detail = this.detail;
    if (detail === null) return null;
    if (detail.kind === "custom_service") {
      // A service this client cannot connect at all says why where the form
      // would be, with nothing to fill in.
      if (detail.unconnectable_reason !== null) return { parameters: [], message: detail.unconnectable_reason };
      // A custom service has no account picker to gate on, and its form cannot
      // be part of the first render: the service does not exist until Approve
      // registers it, so it has no credential fields to build inputs from
      // until then. The first Approve registers it and comes back asking for
      // the form (`approveCustomServiceRequest`), which arrives as feedback.
      return this.manualCredentialsFeedback?.prompt ?? null;
    }
    if (detail.kind !== "predefined" || !this.hasManualCredentialsFormForSelection()) return null;
    if (detail.is_browser_auth_supported && !this.isManualCredentialEntryChosen) return null;
    return this.manualCredentialsFeedback?.prompt ?? detail.manual_credentials;
  }

  /** Whether the visible credential form is reporting a failed attempt rather
   * than giving its opening instruction (a form with no inputs is always one). */
  isManualCredentialsFailureShown(): boolean {
    const prompt = this.manualCredentialsPrompt();
    if (prompt === null) return false;
    return (this.manualCredentialsFeedback?.isRejection ?? false) || prompt.parameters.length === 0;
  }

  /** Whether the view should scroll its failure notice into view now. True at
   * most once per failed approval. */
  takePendingFailureScroll(): boolean {
    if (!this.isFailureScrollPending) return false;
    this.isFailureScrollPending = false;
    return true;
  }

  /** Whether the visible credential form also asks the user to name the account. */
  isManualAccountNameNeeded(): boolean {
    return this.manualCredentialsPrompt() !== null && (this.selectedAccountChoice()?.is_account_name_needed ?? false);
  }

  /** Whether a credential form is open whose inputs are not all filled in yet.
   * A form with no parameters is an error state, not something Approve can fix. */
  private isManualCredentialFormIncomplete(): boolean {
    const prompt = this.manualCredentialsPrompt();
    if (prompt === null) return false;
    if (prompt.parameters.length === 0) return true;
    if (this.isManualAccountNameNeeded() && this.manualAccountName.trim() === "") return true;
    return prompt.parameters.some((parameter) => (this.manualCredentialValues[parameter.name] ?? "").trim() === "");
  }

  /** Whether the Approve button is enabled for the current detail + edits. */
  isApproveAllowed(): boolean {
    const detail = this.detail;
    if (detail === null || this.isApproveBusy || this.isRequestGone) return false;
    if (this.isManualCredentialFormIncomplete()) return false;
    // A stored account waits for the machine to say whether it still works:
    // approved before that, one that does not is granted on credentials the
    // dialog was about to ask for again.
    if (this.isAccountCheckRunning && (this.selectedAccountChoice()?.is_stored ?? false)) return false;
    if (detail.kind === "predefined" || detail.kind === "workspace") {
      return this.checkedPermissions.size > 0;
    }
    if (detail.kind === "file_sharing") {
      const expanded = expandSharePathHome(
        this.filePathValue.trim(),
        detail.home_dir,
      );
      return (
        expanded.length > 0 &&
        isSharePathWithinRoots(expanded, detail.allowed_roots) &&
        !this.isEditedPathUnshareable()
      );
    }
    if (detail.kind === "accounts") return true;
    // Running commands here is granted only while this device's master switch
    // is on: the dialog points at the switch instead of offering Approve.
    if (detail.kind === "remote_execution") return detail.is_setting_enabled;
    // A custom service has nothing to choose: one fixed permission on a scope
    // pinned to one domain. The credential form, once an Approve has come back
    // asking for one, is already covered by the incompleteness check above,
    // as is a service this client cannot connect at all.
    if (detail.kind === "custom_service") return true;
    return false;
  }

  /** Reveal the predefined dialog's full permission editor. The summary is
   * the default reading of the request; only a user who wants to change the
   * grant leaves it, and `hidePermissionEditor` brings them back. */
  showPermissionEditor(): void {
    this.isPermissionEditorShown = true;
    this.redraw();
  }

  /** Turn one switch of the predefined dialog's editor. Turning off a
   * permission the wildcard covers trades the wildcard for every other
   * permission the dialog offers. */
  flipPermission(permission: string, isOn: boolean): void {
    const detail = this.detail;
    if (
      !isOn &&
      detail !== null &&
      detail.kind === "predefined" &&
      isCoveredByWildcard(this.checkedPermissions, permission)
    ) {
      const offered = detail.permission_groups.flatMap((group) =>
        group.rows.map((row) => row.permission),
      );
      this.checkedPermissions = new Set(
        permissionsLeftWithout(offered, permission),
      );
      return;
    }
    if (isOn) this.checkedPermissions.add(permission);
    else this.checkedPermissions.delete(permission);
  }

  /** Leave the editor for the summary, discarding the edits made in it: the
   * way back is "back to the agent's picks", so it restores exactly the set
   * the detail arrived with rather than keeping a half-made selection. */
  hidePermissionEditor(): void {
    const detail = this.detail;
    if (detail !== null && detail.kind === "predefined") {
      this.checkedPermissions = new Set(detail.checked_permissions);
    }
    this.isPermissionEditorShown = false;
    this.redraw();
  }

  /** Whether the path was edited on a desktop that can share only the path
   * the agent asked for (one with no device id to name the file's desktop). */
  isEditedPathUnshareable(): boolean {
    const detail = this.detail;
    if (detail === null || detail.kind !== "file_sharing" || detail.is_edited_path_shareable) return false;
    return expandSharePathHome(this.filePathValue.trim(), detail.home_dir) !== detail.file_path;
  }

  /** Non-empty but out-of-roots file path: show the instant hint (legacy parity). */
  isSharePathHintShown(): boolean {
    const detail = this.detail;
    if (detail === null || detail.kind !== "file_sharing") return false;
    const expanded = expandSharePathHome(
      this.filePathValue.trim(),
      detail.home_dir,
    );
    return (
      expanded.length > 0 &&
      !isSharePathWithinRoots(expanded, detail.allowed_roots)
    );
  }

  /** The choices of a dialog for a computer's own feature, as its grant route takes them. */
  private buildGrantForm(): FormData {
    const form = new FormData();
    const detail = this.detail;
    if (detail === null) return form;
    if (detail.kind === "workspace") {
      for (const permission of this.checkedPermissions)
        form.append("permissions", permission);
      form.append("target_scope", this.targetScope);
    } else if (detail.kind === "file_sharing") {
      form.append("permissions", "file-sharing");
      form.append(
        "file_path",
        expandSharePathHome(this.filePathValue.trim(), detail.home_dir),
      );
      form.append("sync", this.isSharePathSynced ? "true" : "false");
      form.append("sync_conflict", this.sharePathSyncConflict);
    } else {
      // Accounts and remote-execution grants carry no parameters (all-or-nothing approve).
    }
    return form;
  }

  /** What the open credential form carries, or null when no form is up, or
   * the one that is up has nothing to fill in. */
  private typedCredentials(): ApprovalContext["typed"] {
    const prompt = this.manualCredentialsPrompt();
    if (prompt === null || prompt.parameters.length === 0) return null;
    return { valueByParameterName: { ...this.manualCredentialValues }, accountName: this.manualAccountName };
  }

  /** Whether Approve will run a browser sign-in before it grants anything.
   *
   * For a catalog service: whenever the selected choice has no usable
   * credentials -- nothing signed in yet, the picker sitting on "Add account"
   * (a staged choice that signs nothing in until Approve is pressed), an
   * account the agent asked for that is not connected here, or a stored one
   * whose credentials went bad. Reading the selection and not just the payload
   * is the point: it changes as the user works the dropdown. None of it
   * counts for a service latchkey cannot sign in to at all (AWS, Coolify),
   * which connects by the credentials the dialog asks for, nor while the user
   * has chosen to type credentials into that form instead of signing in --
   * the form being up is what says so.
   *
   * A custom service signs in through a browser exactly when its dialog
   * carries a login URL, which it does for a request that names one on a
   * client with a browser to sign in with. */
  isBrowserSignInPending(): boolean {
    const detail = this.detail;
    if (detail === null) return false;
    if (detail.kind === "predefined") {
      if (!detail.is_browser_auth_supported) return false;
      if (this.manualCredentialsPrompt() !== null) return false;
      if (isOnlyNewAccountOffered(detail) || this.selectedAccount === detail.new_account_value) return true;
      return this.selectedAccountChoice()?.is_credential_setup_needed ?? false;
    }
    if (detail.kind === "custom_service") return detail.login_url !== null;
    return false;
  }

  /** Approve: first the one-time Chrome sign-in import offer, when this click
   * is the first that is about to open latchkey's browser and it has never been made;
   * otherwise the approval itself. The offer is a convenience, so a backend
   * that cannot say whether it is due is read as "not due" rather than holding
   * the approval up. */
  async approve(): Promise<void> {
    await this.startApproval(null);
  }

  /** Whether the dialog offers "Allow once": a request for a predefined
   * service whose machine can grant it for a number of requests. */
  isOnceOffered(): boolean {
    const material = this.material;
    return (
      this.detail?.kind === "predefined" &&
      material !== null &&
      material.kind === "THIRD_PARTY" &&
      material.isLimitedGrantServed
    );
  }

  /** "Allow once": approve as Approve does, with a grant that lets one
   * request through and leaves the machine's standing permissions as they
   * are. */
  async approveOnce(): Promise<void> {
    if (!this.isOnceOffered()) return;
    await this.startApproval(ONCE_USE_LIMIT);
  }

  /** Whether the approval that is running was started with "Allow once". */
  isOnceApprovalRunning(): boolean {
    return this.isApproveBusy && this.approvalUseLimit !== null;
  }

  private async startApproval(useLimit: number | null): Promise<void> {
    if (this.selectedId === null || !this.isApproveAllowed()) return;
    if (this.showRefusalOfSelectedRequest()) return;
    this.approvalUseLimit = useLimit;
    // Busy across the status read, so a second click cannot start a second
    // approval while the first is finding out whether to ask.
    this.isApproveBusy = true;
    this.redraw();
    const isOfferDue = await this.shouldOfferBrowserImport();
    this.isApproveBusy = false;
    if (isOfferDue) {
      this.isBrowserImportOfferOpen = true;
      this.browserImportOfferRequestId = this.selectedId;
      // Shown is what counts, whatever the answer: it is offered once.
      void markBrowserImportOffered(this.platform);
      this.redraw();
      return;
    }
    await this.submitApproval();
  }

  /** Whether the sign-in Approve is about to run opens latchkey's own browser,
   * the one the Chrome import fills. A sign-in in the user's own browser is
   * already logged in there, so the import has nothing to give it. */
  isLatchkeyBrowserSignInPending(): boolean {
    const detail = this.detail;
    if (detail === null || !this.isBrowserSignInPending()) return false;
    if (detail.kind === "custom_service") return !detail.is_system_browser_login_supported;
    // On a computer the GitHub app is authorized in the user's own browser,
    // another account of it included, which no catalog says of the service.
    if (this.isGithubAppSignInPending()) return false;
    if (detail.kind !== "predefined" || !detail.is_system_browser_login_supported) return true;
    // The user's own browser serves the first sign-in and a stored account's
    // re-sign-in. Adding an account to a connected service (whether through
    // "Add account" or an account the agent asked for that is not connected
    // here) needs a sign-in where the user can pick an account other than the
    // one logged in: latchkey's ephemeral browser, unless the service asks
    // which account to use in the user's own.
    if (detail.is_system_browser_add_account_supported) return false;
    const isAnyAccountStored = detail.account_choices.some((choice) => choice.is_stored);
    return isAnyAccountStored && !(this.selectedAccountChoice()?.is_stored ?? false);
  }

  private async shouldOfferBrowserImport(): Promise<boolean> {
    if (this.isBrowserImportOfferSettled || !this.isLatchkeyBrowserSignInPending()) return false;
    this.isBrowserImportOfferSettled = true;
    return isBrowserImportOfferDue(this.platform);
  }

  /** "Import from Chrome": run the import, then on to the sign-in the Approve
   * was about to run -- straight away when it worked (the browser that opens
   * is then already logged in), or once the user has read why it did not and
   * chosen to go on. */
  async acceptBrowserImport(): Promise<void> {
    const isImported = await this.browserImport.run();
    if (!isImported) return;
    await this.continueToApproval();
  }

  /** "Skip import" (or "Continue to sign in" after a failed
   * import): on to the approval the click was for. */
  declineBrowserImport(): void {
    if (this.browserImport.isBusy) return;
    void this.continueToApproval();
  }

  /** Close the offer and submit the approval it was holding -- unless the
   * popup has been re-pointed at another request meanwhile, in which case the
   * click that opened the offer was for a request no longer on screen, and
   * the Approve button of the one that is stays for a click that means it. */
  private async continueToApproval(): Promise<void> {
    this.isBrowserImportOfferOpen = false;
    if (this.selectedId !== this.browserImportOfferRequestId) {
      this.redraw();
      return;
    }
    await this.submitApproval();
  }

  /** Backdrop click: the offer goes away and nothing is approved; the Approve
   * button is still there for a click that means it. Ignored while the
   * import runs, since there is no taking that back. */
  dismissBrowserImportOffer(): void {
    if (this.browserImport.isBusy) return;
    this.isBrowserImportOfferOpen = false;
    this.redraw();
  }

  /** An approval that did not resolve its request reports on screen only while
   * that request is still the one shown: the popup can have been re-pointed
   * meanwhile (a browser sign-in takes a while), and the failure is not about
   * the request it shows now. */
  private async submitApproval(): Promise<void> {
    const resolvedId = this.selectedId;
    if (resolvedId === null || !this.isApproveAllowed()) return;
    const material = this.material;
    const isSendingCredentials = this.typedCredentials() !== null;
    this.isApproveBusy = true;
    this.isProgressShown = true;
    this.approvalError = null;
    this.approvalRemedy = null;
    this.unconfirmedVerdict = null;
    // Drop the previous attempt's feedback; the form itself stays visible
    // (it belongs to the detail) with everything the user typed.
    const typed = this.typedCredentials();
    this.manualCredentialsFeedback = null;
    this.redraw();
    try {
      if (material !== null && material.kind === "THIRD_PARTY") {
        this.showApprovalOutcome(resolvedId, await this.approveThirdParty(material, typed), isSendingCredentials);
      } else {
        await this.submitComputerApproval(resolvedId);
      }
    } catch {
      // Whatever is told of a verdict (the list, the page that closes) may
      // throw, and that too reads as an approval that got no answer.
      this.showNoResponse(resolvedId);
    } finally {
      // An approval that stopped may have connected an account or registered a service first, which a
      // read from before it does not show.
      forgetWarmedRequestDetails();
      this.isApproveBusy = false;
      this.isSignInRunning = false;
      this.signInWorkspaceId = null;
      this.redraw();
    }
  }

  private showNoResponse(resolvedId: string): void {
    if (this.selectedId !== resolvedId) return;
    const failure = this.failureOf(APPROVE_REQUEST, { status: 0, body: null });
    this.showApprovalFailure(failure.error, null);
  }

  /** Approve a request for a third-party service: the sequence of operations
   * its kind takes, from the step the last attempt stopped at. */
  private approveThirdParty(
    material: Extract<RequestMaterial, { kind: "THIRD_PARTY" }>,
    typed: ApprovalContext["typed"],
  ): Promise<ApprovalOutcome> {
    const detail = this.detail;
    this.approvalProgress ??= newApprovalProgress(material.state);
    const context: ApprovalContext = {
      platform: this.platform,
      workspaceId: material.request.workspace_id,
      request: material.request,
      isKeptOnMachine: material.isKeptOnMachine,
      thisComputer: material.thisComputer,
      progress: this.approvalProgress,
      isProxyOn: this.isProxyOn,
      useLimit: this.approvalUseLimit,
      typed,
      signInMethod: this.isGithubAppSignInPending() ? GITHUB_APP_SIGN_IN_METHOD : null,
      onSignInRunning: (isRunning) => {
        this.isSignInRunning = isRunning;
        this.signInWorkspaceId = isRunning ? material.request.workspace_id : null;
        this.redraw();
      },
    };
    if (detail !== null && detail.kind === "predefined")
      return approvePredefinedRequest(
        context,
        detail,
        this.selectedAccount,
        submittedPermissions(this.checkedPermissions, detail.wildcard_permission),
      );
    if (detail !== null && detail.kind === "custom_service") return approveCustomServiceRequest(context, detail);
    throw new Error("The dialog on screen is not one this request can be approved from.");
  }

  private showApprovalOutcome(resolvedId: string, outcome: ApprovalOutcome, isSendingCredentials: boolean): void {
    if (outcome.kind === "GRANTED" || outcome.kind === "DENIED") {
      this.finishWithVerdict(resolvedId, outcome.kind, outcome.telling);
      return;
    }
    if (outcome.kind === "ALREADY_RESOLVED") {
      this.finishThirdPartyVerdictGivenElsewhere(resolvedId, outcome.verdict, outcome.isAccountConnected);
      return;
    }
    if (outcome.kind === "FAILED" && outcome.isRequestGone) this.markRequestGone(resolvedId);
    if (this.selectedId !== resolvedId) return;
    this.isProgressShown = false;
    if (outcome.kind === "CANCELLED") {
      // A Cancel that had failed said so; the sign-in has ended all the same.
      this.approvalError = null;
      this.approvalRemedy = null;
      return;
    }
    if (outcome.kind === "NEEDS_CREDENTIALS") {
      // Keep whatever the user already typed: a rejected credential is
      // usually one field away from being right.
      this.manualCredentialsFeedback = {
        prompt: outcome.prompt,
        isRejection: outcome.isRejection && isSendingCredentials,
        details: outcome.details,
      };
      this.isFailureScrollPending = this.isManualCredentialsFailureShown();
      return;
    }
    if (outcome.kind === "SIGNED_IN_AS_ANOTHER_ACCOUNT") {
      this.forgetAccountCheckOf(outcome.account);
      this.redrawFromApprovalState();
      this.showApprovalFailure({ message: outcome.message, details: "" }, null, false);
      return;
    }
    // The request stays pending: show the reason, scrolled into view, and let
    // the user approve again, which starts from the step that failed.
    this.unconfirmedVerdict = outcome.unconfirmed;
    this.showApprovalFailure(outcome.failure.error, outcome.failure.remedy, outcome.failure.isReportable);
  }

  /** Drop what the account check said of `account`, whose credentials a
   * sign-in has stored since. */
  private forgetAccountCheckOf(account: string): void {
    const checked = this.accountCheck;
    if (checked === null) return;
    this.accountCheck = { accounts: checked.accounts.filter((entry) => entry.account !== account) };
  }

  /** Draw the dialog again from the machine as the approval left it, keeping
   * what the user has ticked and picked. */
  private redrawFromApprovalState(): void {
    const material = this.material;
    const progress = this.approvalProgress;
    if (material === null || material.kind !== "THIRD_PARTY" || progress === null) return;
    this.material = { ...material, state: progress.state };
    this.detail = this.detailFrom(this.material);
  }

  /** A request got its verdict from this page: tell whoever listens and
   * close. `telling` resolves to whether the agent was told, which the page
   * does not wait for: a notice that did not reach its chat is said over
   * whatever is on screen by then. */
  private finishWithVerdict(requestId: string, verdict: RequestVerdictWord, telling: Promise<AgentTold>): void {
    const workspaceAgentId = this.workspaceAgentIdOf(requestId);
    this.announceResolved(requestId, VERDICT_BY_WORD[verdict]);
    this.close();
    void telling.then((told) => {
      if (told !== "TOLD") this.raiseNotice(agentNotToldNotice(verdict, told), workspaceAgentId);
    });
  }

  /** Another client gave the request its verdict first: what listens is
   * told that verdict, the dialog closes, and the page says `notice`. */
  private finishAlreadyResolved(
    requestId: string,
    verdict: RequestVerdictWord,
    notice: ClosedRequestNotice = alreadyResolvedNotice(verdict),
  ): void {
    const workspaceAgentId = this.workspaceAgentIdOf(requestId);
    this.announceResolved(requestId, VERDICT_BY_WORD[verdict]);
    this.close();
    this.raiseNotice(notice, workspaceAgentId);
  }

  private raiseNotice(notice: ClosedRequestNotice, workspaceAgentId: string | null): void {
    this.errorDialogs.show({
      title: notice.title,
      error: { message: notice.message, details: "" },
      isBugReportOffered: false,
      workspaceAgentId,
    });
  }

  /** Record on the machine that keeps it the verdict the backend's grant
   * route came to for a request for a computer's own feature, and tell the
   * agent what that route worded for it. */
  private async recordComputerVerdict(
    material: Extract<RequestMaterial, { kind: "COMPUTER" }>,
    verdict: RequestVerdictWord,
    message: string,
  ): Promise<void> {
    const { request } = material;
    const resolvedId = request.request_id;
    const resolution = VERDICT_BY_WORD[verdict];
    const notice = resolutionNoticeFrom(message || requestAnsweredMessage(resolution), resolution, resolvedId);
    const resolved = await this.platform.machine.requests.resolveKept(request.workspace_id, {
      request_id: resolvedId,
      verdict,
    });
    if (!resolved.ok) {
      const given = verdictAlreadyGiven(resolved);
      // This computer's grant was written before the machine was asked, and is no part of the verdict it keeps.
      if (verdict === "GRANTED" && given !== "GRANTED") this.options.onPermissionsChangedWithoutVerdict?.();
      if (given !== null) {
        this.finishComputerVerdictGivenElsewhere(request, verdict, given);
        return;
      }
      const code = refusalCodeOf(resolved);
      const isRequestGone = code === "UNKNOWN_REQUEST" || code === "REQUEST_RESOLVED";
      if (isRequestGone) this.markRequestGone(resolvedId);
      if (this.selectedId !== resolvedId) return;
      if (!isRequestGone) this.unconfirmedVerdict = { verdict, notice };
      const failure = this.failureOf(RESOLVE_REQUEST, resolved);
      this.showApprovalFailure(
        verdict === "GRANTED" ? withGrantOnThisComputer(failure.error, request.kind) : failure.error,
        failure.remedy,
        failure.isReportable,
      );
      return;
    }
    this.finishWithVerdict(resolvedId, verdict, tellAgent(this.platform, request, notice, resolution));
  }

  /** Another client gave a request for a third-party service the verdict
   * `given`. An account this page's approval had connected by then stays,
   * whatever the verdict. */
  private finishThirdPartyVerdictGivenElsewhere(
    requestId: string,
    given: RequestVerdictWord,
    isAccountConnected: boolean,
  ): void {
    const isAccountLeftConnected = given === "DENIED" && isAccountConnected;
    if (isAccountLeftConnected) this.options.onPermissionsChangedWithoutVerdict?.();
    this.finishAlreadyResolved(
      requestId,
      given,
      isAccountLeftConnected ? DENIED_ELSEWHERE_ACCOUNT_CONNECTED_NOTICE : alreadyResolvedNotice(given),
    );
  }

  /** Another client gave a request for a computer's own feature the verdict
   * `given`. `sent` is the verdict this page's approval came to, or null when
   * it came to none: a grant this computer wrote for it stands whatever the
   * machine keeps. */
  private finishComputerVerdictGivenElsewhere(
    request: PermissionRequest,
    sent: RequestVerdictWord | null,
    given: RequestVerdictWord,
  ): void {
    const isGrantedHereAlone = sent === "GRANTED" && given === "DENIED";
    this.finishAlreadyResolved(
      request.request_id,
      given,
      isGrantedHereAlone ? deniedElsewhereGrantedHereNotice(request.kind) : alreadyResolvedNotice(given),
    );
  }

  /** The verdict the machine that keeps `request` holds for it, or null when
   * it holds none, or could not be read. */
  private async verdictKeptFor(request: PermissionRequest): Promise<RequestVerdictWord | null> {
    const kept = await this.platform.machine.requests.listKept(request.workspace_id);
    if (!kept.ok) return null;
    const verdict = kept.body.resolved.find((recorded) => recorded.request_id === request.request_id)?.verdict;
    return verdict === "GRANTED" || verdict === "DENIED" ? verdict : null;
  }

  /** Close the dialog of the selected request on the verdict its machine
   * holds for it, and say whether there was one to close on. A verdict this
   * page sent and never heard of is this page's own, so the agent is sent
   * the notice that went unsent with it. Any other is another client's,
   * which tells the agent itself. */
  private async finishOnVerdictKept(): Promise<boolean> {
    const material = this.material;
    if (material === null || material.kind === "UNAVAILABLE" || !material.isKeptOnMachine) return false;
    const { request } = material;
    const kept = await this.verdictKeptFor(request);
    // Nothing on screen waits for the read: the dialog can have been answered
    // again, re-pointed or closed by the time it answers.
    if (kept === null || this.isClosed || this.isApproveBusy || this.material !== material) return false;
    const unconfirmed = this.unconfirmedVerdict;
    if (unconfirmed !== null && unconfirmed.verdict === kept) {
      const telling = tellAgent(this.platform, request, unconfirmed.notice, VERDICT_BY_WORD[kept]);
      this.finishWithVerdict(request.request_id, kept, telling);
    } else if (material.kind === "COMPUTER") {
      this.finishComputerVerdictGivenElsewhere(request, unconfirmed?.verdict ?? null, kept);
    } else {
      const isAccountConnected = this.approvalProgress?.didConnectAccount ?? false;
      this.finishThirdPartyVerdictGivenElsewhere(request.request_id, kept, isAccountConnected);
    }
    return true;
  }

  /** Approve a request for a computer's own feature, through the grant route it has. */
  private async submitComputerApproval(resolvedId: string): Promise<void> {
    const material = this.material;
    const body = this.buildGrantForm();
    const result = await this.platform.machine.requests.grant(resolvedId, body);
    // An approval answered with something that is not JSON is told as one
    // that got no answer.
    if (result.status === 0 || (result.ok && !isReadableAnswer(result.body))) {
      this.showNoResponse(resolvedId);
      return;
    }
    if (!result.ok) {
      const isResolved = isRequestResolvedFromBody(result.body);
      if (isResolved) this.markRequestGone(resolvedId);
      if (this.selectedId !== resolvedId) return;
      this.showApprovalFailure(
        errorFromSentenceResponse(
          APPROVE_WHAT_FAILED,
          { status: result.status, body: result.body },
          { isRetryable: !isResolved },
        ),
        remedyFromBody(result.body),
        // 409: someone else answered it first.
        result.status !== 409,
      );
      return;
    }
    const data = result.body as GrantResponse;
    if (data.outcome === "GRANTED" || data.outcome === "DENIED") {
      if (material !== null && material.kind === "COMPUTER" && material.isKeptOnMachine) {
        await this.recordComputerVerdict(material, data.outcome, data.message ?? "");
        return;
      }
      // CLEANUP: delete this ending, with the verdict the backend's /requests/<id>/grant route records and
      // tells the agent itself, in phase 14 of specs/web-desktop-consolidation/spec.md, once every machine keeps
      // and answers its own requests.
      this.finishWithVerdict(resolvedId, data.outcome, Promise.resolve("TOLD"));
      return;
    }
    if (this.selectedId !== resolvedId) return;
    this.isProgressShown = false;
    // FAILED (and anything unrecognized): request stays pending; show
    // the reason, scrolled into view, and let the user retry.
    this.showApprovalFailure(
      {
        message: data.message || fallbackErrorSentence(APPROVE_WHAT_FAILED),
        details: data.detail ?? "",
      },
      data.remedy ?? null,
    );
  }

  /** End the browser sign-in an approval is waiting on. The approval then
   * ends as cancelled, and the request waits for another Approve. */
  async cancelSignIn(): Promise<void> {
    const workspaceId = this.signInWorkspaceId;
    if (!this.isSignInRunning || workspaceId === null) return;
    const cancelled = await this.platform.machine.credentials.cancelSignIn(workspaceId);
    // The sign-in still runs, and Approve stays busy for as long as it does.
    if (cancelled.ok || this.signInWorkspaceId !== workspaceId || !this.isSignInRunning) return;
    const failure = this.failureOf(CANCEL_SIGN_IN, cancelled);
    this.showApprovalFailure(failure.error, failure.remedy, failure.isReportable);
    this.redraw();
  }

  private showApprovalFailure(error: UserFacingError, remedy: ErrorRemedy | null, isReportable = true): void {
    this.isProgressShown = false;
    this.isFailureScrollPending = true;
    this.approvalError = error;
    this.approvalRemedy = remedy;
    this.isApprovalErrorReportable = isReportable;
  }

  /** `requestId` has a verdict while its failure is still being read: the list
   * drops it now, and if it is still the one on screen the dialog keeps the
   * reason up with only Close to press. The popup can have been re-pointed
   * while the approval ran, and the request it shows then can still be answered. */
  private markRequestGone(requestId: string): void {
    this.options.onGone?.(requestId);
    if (this.selectedId === requestId) this.isRequestGone = true;
  }

  /** Show why this computer cannot answer the request on screen, when it
   * cannot, and say whether it did. Asked before either verdict is sent: the
   * backend refuses both, and a Deny does not wait to hear that. The request
   * stays pending for a computer that can answer it. */
  private showRefusalOfSelectedRequest(): boolean {
    const notice = this.cards.find((card) => card.id === this.selectedId)?.refusal_notice ?? null;
    if (notice === null) return false;
    // Not a failure to report: nothing went wrong.
    this.showApprovalFailure({ message: notice.message, details: notice.detail }, notice.remedy, false);
    this.redraw();
    return true;
  }

  deny(): void {
    const resolvedId = this.selectedId;
    if (resolvedId === null) return;
    if (this.showRefusalOfSelectedRequest()) return;
    this.denyingIds.add(resolvedId);
    const material = this.material;
    const workspaceAgentId = this.workspaceAgentIdOf(resolvedId);
    this.announceResolved(resolvedId, "denied");
    // Fire-and-forget (keepalive) so the user never waits on the round trip
    // that tells the agent.
    if (material !== null && material.kind !== "UNAVAILABLE" && material.isKeptOnMachine) {
      void this.denyOnMachine(material, workspaceAgentId);
    } else if (material !== null && (material.kind === "THIRD_PARTY" || material.kind === "MACHINE_UNREADABLE")) {
      void this.denyThirdParty(material, workspaceAgentId);
    } else {
      // CLEANUP: delete this fallback with the backend's /requests/<id>/deny route, in phase 14 of
      // specs/web-desktop-consolidation/spec.md, once every machine keeps and answers its own requests.
      void this.platform.machine.requests.deny(resolvedId);
    }
    this.close();
  }

  // CLEANUP: delete `denyThirdParty`, and the branch of `deny` that calls it, with the backend's
  // requests/<id>/resolve route, in phase 14 of specs/web-desktop-consolidation/spec.md, once every machine keeps
  // and answers its own requests.
  /** Deny a request for a third-party service: its verdict alone, with the
   * notice that tells the agent. */
  private async denyThirdParty(
    material: Extract<RequestMaterial, { kind: "THIRD_PARTY" | "MACHINE_UNREADABLE" }>,
    workspaceAgentId: string | null,
  ): Promise<void> {
    const { request } = material;
    // Sent first, and kept alive: the verdict has to outlive the page.
    const resolving = this.platform.machine.requests.resolve(request.workspace_id, request.request_id, {
      verdict: "DENIED",
      notice: resolutionNotice(this.denialMessage(material), "denied", request.request_id),
    });
    await this.removeAbandonedRegistration(request, workspaceAgentId);
    const resolved = await resolving;
    if (!resolved.ok) this.showDenialNotRecorded(request.request_id, resolved, workspaceAgentId);
  }

  /** A denial was announced when its dialog closed, and its verdict was then
   * refused or went unanswered. A request that is gone, or has a verdict
   * already, leaves nothing to say. Any other is still pending: the page
   * says so over whatever is on screen, and the list it was dropped from is
   * read again. The agent is told nothing. */
  private showDenialNotRecorded(
    requestId: string,
    refused: Extract<RequestResult, { ok: false }>,
    workspaceAgentId: string | null,
  ): void {
    const code = refusalCodeOf(refused);
    if (code === "UNKNOWN_REQUEST" || code === "REQUEST_RESOLVED") return;
    this.denyingIds.delete(requestId);
    const failure = this.failureOf(DENY_REQUEST, refused);
    this.errorDialogs.show({
      title: DENIAL_NOT_RECORDED_TITLE,
      error: failure.error,
      isBugReportOffered: failure.isReportable,
      workspaceAgentId,
    });
    this.options.onDenialNotRecorded?.(requestId);
  }

  /** Deny a request the workspace's machine keeps, whatever its kind: the
   * machine records the verdict, and the agent is then told from here. The
   * page has closed by the time either answers, so what is left to say is
   * raised over whatever is on screen. */
  private async denyOnMachine(material: PendingMaterial, workspaceAgentId: string | null): Promise<void> {
    const { request } = material;
    const message =
      material.kind === "COMPUTER"
        ? computerRequestDeniedMessage(request.kind, request.payload)
        : this.denialMessage(material);
    // Sent first, and kept alive where the platform's sender can: the verdict
    // is to outlive the page.
    const resolving: Promise<RequestResult> = this.platform.machine.requests.resolveKept(request.workspace_id, {
      request_id: request.request_id,
      verdict: "DENIED",
    });
    if (material.kind !== "COMPUTER") await this.removeAbandonedRegistration(request, workspaceAgentId);
    const resolved = await resolving;
    if (!resolved.ok) {
      const code = refusalCodeOf(resolved);
      // A refusal that says the request is answered or unknown is the
      // machine's own account of it. After any other failure the machine may
      // have recorded a verdict whose answer never came back.
      const isAccountedFor = code === "UNKNOWN_REQUEST" || code === "REQUEST_RESOLVED";
      const kept = isAccountedFor ? verdictAlreadyGiven(resolved) : await this.verdictKeptFor(request);
      // Approved somewhere else first: the denial announced here is taken back.
      if (kept === "GRANTED") {
        this.announceResolved(request.request_id, "granted");
        this.raiseNotice(alreadyResolvedNotice("GRANTED"), workspaceAgentId);
        return;
      }
      if (isAccountedFor || kept === null) {
        this.showDenialNotRecorded(request.request_id, resolved, workspaceAgentId);
        return;
      }
    }
    const notice = resolutionNotice(message, "denied", request.request_id);
    const told = await tellAgent(this.platform, request, notice, "denied");
    if (told !== "TOLD") this.raiseNotice(agentNotToldNotice("DENIED", told), workspaceAgentId);
  }

  /** Take back a registration this dialog's approval made and connected
   * nothing to, with the denial of the request that asked for it. The page
   * has closed by then, so a removal that failed is said over whatever is
   * on screen. */
  private async removeAbandonedRegistration(request: PermissionRequest, workspaceAgentId: string | null): Promise<void> {
    const progress = this.approvalProgress;
    if (request.kind !== "custom-service" || progress === null || !progress.didRegisterService || progress.account !== null)
      return;
    const payload = readCustomServicePayload(request);
    const serviceName = customServiceName(payload.domain, payload.scheme);
    const removed = await this.platform.machine.services.remove(request.workspace_id, { service: serviceName });
    if (removed.ok) return;
    const failure = this.failureOf(removeRegistrationAction(payload.domain), removed);
    this.errorDialogs.show({
      title: REGISTRATION_NOT_REMOVED_TITLE,
      error: failure.error,
      isBugReportOffered: failure.isReportable,
      workspaceAgentId,
    });
  }

  /** What the agent is told of a denial. A dialog that offered nothing but
   * Deny says why, so the agent does not ask again for what no one here can
   * set up. */
  private denialMessage(material: Extract<RequestMaterial, { kind: "THIRD_PARTY" | "MACHINE_UNREADABLE" }>): string {
    const { request } = material;
    const detail = this.detail;
    if (request.kind === "custom-service") {
      const payload = readCustomServicePayload(request);
      const baseApiUrl = baseApiUrlForDomain(payload.domain, payload.scheme);
      // The catalog an approval read last may show the service another way
      // than the one the dialog was drawn from.
      const catalog = (this.approvalProgress?.state ?? (material.kind === "THIRD_PARTY" ? material.state : null))?.catalog;
      if (catalog === undefined) return customServiceDeniedMessage(baseApiUrl);
      const connect = customServiceConnect(
        existingCustomService(catalog, payload),
        payload,
        this.platform.capabilities.hasServiceSignIn,
      );
      if (connect === "NEEDS_BROWSER_SIGN_IN") return customServiceDeniedNeedsBrowserSignInMessage(baseApiUrl);
      return isCustomServiceUnconnectable(catalog, payload)
        ? customServiceDeniedCannotSetUpMessage(baseApiUrl)
        : customServiceDeniedMessage(baseApiUrl);
    }
    const scope = readPredefinedPayload(request).scope;
    const found = material.kind === "THIRD_PARTY" ? findScope(material.state.catalog, scope) : null;
    // Even a request for a scope the catalog lacks can be denied, by its scope's own name.
    const displayName = found?.info.displayName ?? scope;
    if (detail === null || detail.kind !== "predefined" || !isPredefinedDialogUnanswerable(detail))
      return predefinedDeniedMessage(displayName);
    // A service that signs in through a browser can be set up, by a client
    // that has one: the agent is told so, and not that no one can.
    return found?.service.sign_in.is_browser_supported === true
      ? predefinedDeniedNeedsBrowserSignInMessage(displayName)
      : predefinedDeniedCannotSetUpMessage(displayName);
  }

  /** Record `requestIds` as the pending set already on screen, so the first
   * live reconciliation after an open does not refetch what it just loaded. */
  markPendingSetSeen(requestIds: readonly string[], lapsedIds: readonly string[] = []): void {
    this.lastPendingKey = pendingKeyOf(requestIds, lapsedIds);
  }

  /** React to a live pending-set change (from the requests store).
   * `lapsedIds` are the requests that left the set because their machine
   * could not be read. */
  async refreshIfPendingChanged(requestIds: readonly string[], lapsedIds: readonly string[] = []): Promise<void> {
    // A running approval owns the pane -- it may be waiting on a browser
    // sign-in -- and the key is left unconsumed so this reconciles once it
    // finishes.
    if (this.isApproveBusy) return;
    // A failed attempt has its own retry running; asking again before it is due
    // is the loop this paces. The key is left unconsumed, so the retry that
    // does land still reconciles this set.
    if (this.listErrorMessage !== null && this.nowMs() < this.nextListRetryAtMs) return;
    const key = pendingKeyOf(requestIds, lapsedIds);
    if (key === this.lastPendingKey) return;
    const selected = this.selectedId;
    // A machine that could not be read says nothing of its requests: the one
    // on screen stays as it is, with the card its workspace is read from. The
    // key is left unconsumed, so whatever else changed is reconciled once the
    // machine answers again or another request is selected.
    if (selected !== null && lapsedIds.includes(selected)) return;
    this.lastPendingKey = key;
    // Only a request this popup HAD pending can have been resolved out from
    // under it. A selection that was never in the queue is a stale link the
    // user followed on purpose -- it is already saying the request is gone, and
    // advancing would swap an unrelated machine's live Approve/Deny form in
    // under a click aimed at dismissing it (see requestedSelection in
    // InboxPage.ts).
    const wasPending =
      selected !== null && this.cards.some((card) => card.id === selected);
    if (wasPending && !requestIds.includes(selected)) {
      // Resolved on another surface (another window, the agent giving up):
      // close rather than leave a form up that can no longer be submitted.
      // The list it came from is told first -- it is what the closing page
      // hands the reader back to, and a row for a request that is already gone
      // is exactly what it must not hand them back to.
      if (this.approvalError !== null) {
        // The failure may be of a verdict the request's machine recorded all
        // the same, which leaves nothing to try again and an agent to tell.
        // One that already said the request has a verdict has nothing to add.
        const isFinished = !this.isRequestGone && (await this.finishOnVerdictKept());
        // Any other failure that ended it (an approval the workspace would
        // not take) is still being read; it goes when the reader closes it.
        if (!isFinished) this.markRequestGone(selected);
        this.redraw();
        return;
      }
      this.options.onGone?.(selected);
      this.close();
      return;
    }
    await this.loadList();
    // A page that names no request shows whatever is pending, and where the
    // pending requests are read and not sent, the first of them can be read
    // after the page has opened on none.
    if (selected === null) {
      const firstPending = this.cards.find((card) => !this.denyingIds.has(card.id));
      if (this.selectedId === null && !this.isClosed && firstPending !== undefined) await this.select(firstPending.id);
      return;
    }
    // A page can open on a request before anything has said it is pending,
    // where the pending requests are read and not sent. It then reads as
    // gone, and is read again once it is named as waiting. While a request is
    // being read, the detail is still that of the one selected before it.
    if (
      this.selectedId === selected &&
      !this.isDetailLoading &&
      this.detail?.kind === "unavailable" &&
      requestIds.includes(selected)
    )
      await this.reloadDetail();
  }
}
