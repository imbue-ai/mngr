// The creation page (/creating/<create_attempt_id>), the one page every create attempt shows
// (specs/onboarding-tweaks, section 2): a heading, and under it the build's progress, or what went wrong and the
// ways forward.
//
// Everything it draws comes from the attempt's detail, so the page is the same whoever submitted the create and
// after any reload: a live attempt follows the real create (its steps, progress and log lines), a failed one offers
// Retry, Run on this computer and Dismiss, and one the app closed on offers Retry and Discard. A create that failed
// once its workspace was made offers Dismiss, which keeps the workspace, and Discard, which removes it, and no
// Retry: the workspace holds its name. Retry reopens the create form as a modal prefilled from the attempt's record.
//
// A create that delivers no lines of its output (the web's) is drawn with a checklist of what it does in the log's
// place (models/createChecklist.ts), which a create the page was opened for brings in with an opening animation.
//
// When the attempt is done the workspace loads under the shell's cover (models/firstRunCover.ts), which carries
// this page's heading on and lowers once the workspace has its provider page, or its chat, on screen. A create
// that says its workspace can be loaded while it goes on loads it under the cover from then, and the cover stays
// until that create has also ended as done; one that ends any other way comes back to this page. For a
// workspace created with an app the cover says the workspace is ready and what installing it came to, and waits
// for Continue; the workspace's installer leaves that, and the message that finishes or retries the install, for
// the chat the workspace opens.

import m from "mithril";
import { getAppContext } from "../../app-context";
import type {
  AppInstallStatus,
  CreateAttemptDetail,
  CreateAttemptFailure,
  CreateAttemptOwner,
  CreateAttemptRequestSummary,
} from "../../models/create";
import { CreateAttemptWatcher, fetchCreateAttemptDetail } from "../../models/create";
import { CreateChecklistClock } from "../../models/createChecklist";
import type { FailureCopy } from "../../models/createFailureCopy";
import { failureCopy, interruptedLine, retryLabel } from "../../models/createFailureCopy";
import type { ErrorAction, UserFacingError } from "../../models/errors";
import { errorFromResponse, fallbackErrorSentence } from "../../models/errors";
import { SETTING_UP_LINE, SETTING_UP_LONG_LINE, creationHeading, firstNameOf } from "../../models/firstRun";
import { firstRunCover } from "../../models/firstRunCover";
import { ProgressDisplay } from "../../models/progress";
import { isReducedMotion } from "../../models/wash";
import { postWelcomeChatLanding } from "../../models/welcomeChat";
import { webLogin } from "../../models/webLogin";
import { welcomeChatArrival } from "../../models/welcomeChatArrival";
import { askComputer } from "../../platform/adapter";
import { getPlatform } from "../../platform/current";
import { updateAppActions } from "../components/ErrorDisplay";
import { Spinner } from "../components/Spinner";
import { createFormModal } from "./CreatePage";
import { signInOutcome } from "./create/sign-in-gate";
import { createChecklist } from "./create/CreateChecklist";
import { CreateFailure } from "./create/CreateFailure";
import { HANGING_STATUS_CLASS, firstRunWelcome, settingUpStatus } from "./create/FirstRunWelcome";

/** The most create-log lines a failure's details carry. */
const FAILURE_LOG_MAX_LINES = 1000;
/** How far from the log's end the reader may be and still count as reading its end. */
const LOG_PIN_SLACK_PX = 4;
/** What the browser sign-in says when a failed create waits on it. */
export const SIGN_IN_TO_RETRY_MESSAGE =
  "Your Imbue sign-in has expired. Sign in again, and your workspace will be created as you asked.";
/** The column a failure or a notice is read in, under the heading. */
const NOTICE_COLUMN_CLASS = "mt-[60px] w-full max-w-[720px] text-primary";

interface CreatingState {
  createAttemptId: string;
  detail: CreateAttemptDetail | null;
  watcher: CreateAttemptWatcher | null;
  isDone: boolean;
  /** Whether the page has left for the workspace of a create that still goes on. */
  isEntered: boolean;
  isFailed: boolean;
  /** Why a live attempt failed, once it has. */
  failure: CreateAttemptFailure | null;
  /** What installing the attempt's app came to, for a workspace created with one, once that step has finished. */
  appInstall: AppInstallStatus | null;
  /** The bar, fed by the status polls and extrapolated between them. */
  progress: ProgressDisplay;
  logLines: string[];
  /** What the create has reported of its steps and when, which its checklist is read from. */
  checklist: CreateChecklistClock;
  /** When the create's latest progress was read; null until it has reported any. */
  progressReadAtMs: number | null;
  isLogOpen: boolean;
  /** Whether the log is kept scrolled to its end as lines arrive: it is until the reader scrolls up. */
  isLogPinnedToEnd: boolean;
  /** How many lines the log was last pinned at, so a redraw with no new line moves nothing. */
  pinnedLogLineCount: number;
  isActionPending: boolean;
  isRetryFormOpen: boolean;
  /** Whether the retry form creates as soon as it has loaded the attempt: the sign-in it waited on has landed. */
  isRetryCreatedOnOpen: boolean;
  /** Whether a sign-in this page asked for, so the failed create can be retried, is still under way. */
  isAwaitingSignInForRetry: boolean;
  /** The retry form runs the attempt on this computer ("Run on this computer"). */
  isRetryRunHere: boolean;
  /** The run-here form also turns Imbue Cloud backups and sharing off: the account can't use Imbue Cloud at all. */
  isRetryImbueCloudRefused: boolean;
  /** A discard of what an interrupted attempt left, or of the workspace a failed attempt made: running, or why it
   * failed. */
  discard: { phase: "removing" } | { phase: "failed"; error: UserFacingError } | null;
  /** Stops the wait on a running discard when the page is left. */
  discardWait: AbortController | null;
  /** Set once the page is left or a later attempt takes it over, so a pending answer is dropped. */
  isStopped: boolean;
  progressTimer: ReturnType<typeof setInterval> | null;
}

/** The workspace a finished create's address enters; the shell resolves either coordinate. */
function workspaceIdFromRedirect(redirectUrl: string): string | null {
  return getPlatform().workspace.addresses.workspaceIdOf(redirectUrl);
}

export function enterWorkspaceFromRedirect(redirectUrl: string): void {
  const workspaceId = workspaceIdFromRedirect(redirectUrl);
  if (workspaceId !== null) {
    getAppContext().shell.enterWorkspace(workspaceId);
  } else {
    window.location.href = redirectUrl;
  }
}

/** Everything under a failed create: the raw error, then the end of its create log. */
function failureDetails(error: string, logLines: readonly string[]): string {
  const log = logLines.slice(-FAILURE_LOG_MAX_LINES).join("\n");
  return [error, log !== "" ? `Create log:\n${log}` : ""].filter((part) => part !== "").join("\n\n");
}

function freshState(createAttemptId: string): CreatingState {
  return {
    createAttemptId,
    detail: null,
    watcher: null,
    isDone: false,
    isEntered: false,
    isFailed: false,
    failure: null,
    appInstall: null,
    progress: new ProgressDisplay(),
    logLines: [],
    checklist: new CreateChecklistClock(),
    progressReadAtMs: null,
    isLogOpen: false,
    isLogPinnedToEnd: true,
    pinnedLogLineCount: 0,
    isActionPending: false,
    isRetryFormOpen: false,
    isRetryCreatedOnOpen: false,
    isAwaitingSignInForRetry: false,
    isRetryRunHere: false,
    isRetryImbueCloudRefused: false,
    discard: null,
    discardWait: null,
    isStopped: false,
    progressTimer: null,
  };
}

function attemptIdOf(vnode: m.Vnode): string {
  return (vnode.attrs as { agentId?: string }).agentId ?? "";
}

/** The attempt's owner facts and its workspace's name, from whichever form of the detail carries them. */
function attemptFacts(detail: CreateAttemptDetail): { owner: CreateAttemptOwner; workspaceName: string } {
  const source = detail.kind === "record" ? detail.record : detail.live;
  return {
    owner: { is_first_workspace: source?.is_first_workspace ?? false, account_id: source?.account_id ?? "" },
    workspaceName: source?.workspace_name ?? "",
  };
}

/** The page's heading: the welcome, by the owner's first name, for a first workspace; else the workspace's name. */
export function headingFor(detail: CreateAttemptDetail): string {
  const { owner, workspaceName } = attemptFacts(detail);
  const entry = getAppContext().stores.accounts.accounts.find((account) => account.user_id === owner.account_id);
  const firstName =
    entry === undefined ? "" : firstNameOf({ displayName: entry.display_name ?? "", email: entry.email });
  return creationHeading(owner.is_first_workspace, firstName, workspaceName);
}

export const CreatingPage: m.ClosureComponent = () => {
  // Reassigned per attempt: the router keeps this instance across
  // /creating/<a> -> /creating/<b> (the retry's route change), so every helper
  // reads the variable rather than a captured object.
  let state: CreatingState = freshState("");

  /**
   * Load the workspace, which opens its own first chat, under the shell's cover, which carries this page's heading
   * on (and what installing the workspace's app came to, when it was created with one) and lowers only when the
   * workspace has its provider page, or its chat, on screen and the create has ended as done. `isCreateDone` is
   * settled already for a create that is over. For one that goes on while its workspace loads it settles after this
   * page is gone: a create that then does not end as done takes the cover down and comes back to this page, which
   * is handed how it ended.
   */
  function beginEntry(redirectUrl: string, isCreateDone: Promise<boolean>): void {
    const own = state;
    const detail = own.detail;
    if (detail === null) return;
    const startedAtMs = Date.now();
    const workspaceId = workspaceIdFromRedirect(redirectUrl);
    firstRunCover.raise(own.createAttemptId, headingFor(detail), own.appInstall);
    void Promise.all([welcomeChatArrival.begin(), isCreateDone]).then(([landing, isDone]) => {
      if (!isDone) return;
      firstRunCover.markReady(own.createAttemptId);
      // The landing is recorded in the user's computer's log.
      if (landing === null || !getPlatform().capabilities.hasComputer) return;
      void postWelcomeChatLanding(own.createAttemptId, landing, Date.now() - startedAtMs).catch(
        (error: unknown) => {
          console.warn("The landing in the new workspace could not be recorded:", error);
        },
      );
    });
    void isCreateDone.then((isDone) => {
      // A cover that is no longer this attempt's is a workspace the user has left, or a later attempt's.
      if (isDone || firstRunCover.state?.createAttemptId !== own.createAttemptId) return;
      welcomeChatArrival.cancel();
      firstRunCover.lower();
      const shell = getAppContext().shell;
      const displayed = shell.displayedWorkspaceAnyId;
      if (displayed !== null && shell.stores.workspaces.toAgentScopedId(displayed) === workspaceId)
        m.route.set(`/creating/${own.createAttemptId}`);
    });
    enterWorkspaceFromRedirect(redirectUrl);
  }

  function startWatching(isTryAgain: boolean): void {
    state.watcher = new CreateAttemptWatcher(state.createAttemptId, {
      onAppInstall(appInstall) {
        state.appInstall = appInstall;
      },
      onEntryOpen(redirectUrl, isCreateDone) {
        state.isEntered = true;
        beginEntry(redirectUrl, isCreateDone);
      },
      onDone(redirectUrl) {
        state.isDone = true;
        if (!state.isEntered) beginEntry(redirectUrl, Promise.resolve(true));
      },
      onFailed(failure) {
        state.isFailed = true;
        state.failure = failure;
      },
      onLogLines(lines) {
        state.logLines.push(...lines);
      },
      onProgress(progress, readAtMs) {
        state.progress.apply(progress, readAtMs);
        state.progressReadAtMs = readAtMs;
      },
      onStep(step) {
        // Only a create with no log is drawn with the checklist. Such a create estimates its own progress and
        // reads it as each step begins, so the first reading the page is handed says when the step it finds the
        // create on began.
        if (getPlatform().capabilities.hasOperationLogs) return;
        state.checklist.noteStep(step, Date.now(), state.progressReadAtMs, isReducedMotion());
      },
      onLost() {
        // Where the user's computer keeps a record of the attempt, the page stays and reads it again. Where
        // nothing does, the page has nothing to show, and the home page lists the workspace if one was made.
        if (!getPlatform().capabilities.hasComputer) getAppContext().shell.routeToHub();
      },
    });
    state.watcher.start(isTryAgain);
    // Keep the bar moving between polls (a poll redraws only when it answers).
    state.progressTimer = setInterval(() => m.redraw(), 250);
  }

  function dismissAttempt(): void {
    state.isActionPending = true;
    askComputer(getPlatform(), "hasComputer", (computer) => computer.createAttempts.dismiss(state.createAttemptId))
      .then((result) => {
        // Any answer leaves the page; a request that got none keeps it, as below.
        if (result.status === 0) throw new Error("no response");
        getAppContext().shell.routeToHub();
      })
      .catch(() => {
        state.isActionPending = false;
        m.redraw();
      });
  }

  /**
   * Discard what an attempt left, staying on the page until the discard
   * answers. For an interrupted attempt that is when its leftovers are gone,
   * and only then does the row leave the list. For an attempt that made its
   * workspace it is when the workspace's destroy has begun, whose end the
   * home page shows.
   */
  function discardAttempt(): void {
    const own = state;
    const workspaceName =
      own.detail?.record?.workspace_name || own.detail?.live?.workspace_name || "the workspace";
    const whatFailed = `Imbue Studio couldn't remove what was left of ${workspaceName}`;
    const fail = (error: UserFacingError): void => {
      own.discard = { phase: "failed", error };
      own.isActionPending = false;
      m.redraw();
    };
    own.isActionPending = true;
    own.discard = { phase: "removing" };
    const wait = new AbortController();
    own.discardWait = wait;
    void askComputer(getPlatform(), "hasComputer", (computer) =>
      computer.createAttempts.discard(own.createAttemptId, { signal: wait.signal }),
    ).then((result) => {
      // Another attempt took the page over, or the page is gone.
      if (state !== own || own.isStopped) return;
      if (!result.ok) fail(errorFromResponse(whatFailed, result));
      else if (result.body.isDiscarded) getAppContext().shell.routeToHub();
      else fail({ message: fallbackErrorSentence(whatFailed), details: result.body.log });
    });
  }

  /** Keep the log's end in view as lines arrive, unless the reader has scrolled up to read something. */
  function pinLogToEnd(element: HTMLElement): void {
    if (!state.isLogPinnedToEnd || state.logLines.length === state.pinnedLogLineCount) return;
    state.pinnedLogLineCount = state.logLines.length;
    element.scrollTop = element.scrollHeight;
  }

  function retryForm(): m.Children {
    return createFormModal({
      key: "creating-retry-form",
      id: "creating-retry-form",
      onClose: () => {
        state.isRetryFormOpen = false;
        state.isRetryCreatedOnOpen = false;
      },
      retryId: state.createAttemptId,
      isCreatedOnOpen: state.isRetryCreatedOnOpen,
      initialPreset: state.isRetryRunHere ? "local" : undefined,
      isImbueCloudRefused: state.isRetryImbueCloudRefused,
      backdrop: "wash",
      onSubmitted: (operationId: string) => {
        state.isRetryFormOpen = false;
        m.route.set(`/creating/${operationId}`);
      },
    });
  }

  /** Sign in again for a create that failed on an expired session; the retry goes out once the sign-in lands. */
  function signInToRetry(): void {
    state.isAwaitingSignInForRetry = true;
    void webLogin.start(SIGN_IN_TO_RETRY_MESSAGE);
  }

  /**
   * Settle the sign-in the retry waits on; the page calls this on every
   * update. Once it lands, the retry form opens prefilled and creates on its
   * own; a sign-in closed without signing in leaves the failure as it was.
   */
  function syncSignInToRetry(): void {
    if (!state.isAwaitingSignInForRetry) return;
    // Only the flow's own verdict settles it: the page has no accounts-frame signal of its own.
    switch (signInOutcome(webLogin.state, false)) {
      case "signed-in":
        state.isAwaitingSignInForRetry = false;
        webLogin.noteSignedIn();
        webLogin.dismiss();
        state.isRetryCreatedOnOpen = true;
        openRetryForm(false);
        m.redraw();
        return;
      case "abandoned":
        state.isAwaitingSignInForRetry = false;
        return;
      case "pending":
        return;
    }
  }

  function openRetryForm(isRunHere: boolean, isImbueCloudRefused = false): void {
    state.isRetryRunHere = isRunHere;
    state.isRetryImbueCloudRefused = isImbueCloudRefused;
    state.isRetryFormOpen = true;
  }

  /**
   * A failed attempt's ways forward, the sure fix first: Update Imbue Studio,
   * Run on this computer, Retry (which works only once the cause is dealt
   * with; "Sign in and retry" for a create whose account must sign in again),
   * then Dismiss, and Discard where the attempt made its workspace. A
   * non-empty `retryUnavailableReason` holds Retry, disabled with the reason
   * on hover; nothing in the row is emphasized then, since a disabled answer
   * never leads.
   */
  function failureActions(copy: FailureCopy, retryUnavailableReason: string): ErrorAction[] {
    const capabilities = getPlatform().capabilities;
    const isRetryHeld = retryUnavailableReason !== "";
    // A retry is prefilled from the attempt's record, and a dismissal removes
    // that record: both are the user's computer's.
    const retry: ErrorAction[] = copy.isRetryOffered && capabilities.hasComputer
      ? [
          {
            label: copy.isSignInRequired ? "Sign in and retry" : retryLabel(capabilities),
            isDisabled: isRetryHeld,
            tooltip: isRetryHeld ? retryUnavailableReason : undefined,
            onclick: () => {
              if (isRetryHeld) return;
              if (copy.isSignInRequired) signInToRetry();
              else openRetryForm(false);
            },
          },
        ]
      : [];
    return [
      ...(copy.isUpdateOffered ? updateAppActions() : []),
      ...(copy.isRunHereOffered
        ? [{ label: "Run on this computer", onclick: () => openRetryForm(true, copy.isImbueCloudUnusable) }]
        : []),
      ...retry,
      ...(capabilities.hasComputer
        ? [
            {
              label: "Dismiss",
              isDismissal: true,
              onclick: () => {
                if (!state.isActionPending) dismissAttempt();
              },
            },
          ]
        : // With no record of the attempt there is nothing to retry from or to dismiss. What is tried again is
          // the create itself, and a workspace it left is on the home page like any other.
          [
            ...(copy.isRetryOffered
              ? [
                  {
                    id: "resume",
                    label: retryLabel(capabilities),
                    onclick: () => loadAttempt(state.createAttemptId, true),
                  },
                ]
              : []),
            {
              id: "creating-leave",
              label: "Back to home",
              isDismissal: true,
              onclick: () => getAppContext().shell.routeToHub(),
            },
          ]),
      // The attempt's record, which names the workspace it made, is kept on
      // the user's computer.
      ...(copy.isDiscardOffered && capabilities.hasComputer
        ? [
            {
              label: "Discard",
              isDismissal: true,
              onclick: () => {
                if (!state.isActionPending) discardAttempt();
              },
            },
          ]
        : []),
    ];
  }

  /** An interrupted attempt's question: Retry, or Discard. A non-empty
   * `retryUnavailableReason` holds Retry, says why, and leaves Discard -- the
   * answer that works -- leading the row. */
  function interruptedActions(retryUnavailableReason: string): ErrorAction[] {
    const isRetryHeld = retryUnavailableReason !== "";
    const discard: ErrorAction = {
      id: "discard",
      label: "Discard",
      onclick: () => {
        if (!state.isActionPending) discardAttempt();
      },
    };
    const retry: ErrorAction = {
      id: "retry",
      label: "Retry",
      isDisabled: isRetryHeld,
      tooltip: isRetryHeld ? retryUnavailableReason : undefined,
      onclick: () => {
        if (!isRetryHeld) openRetryForm(false);
      },
    };
    return isRetryHeld ? [discard, retry] : [retry, discard];
  }

  /**
   * A failed attempt: our sentence, its details and report button, and the ways forward it allows.
   *
   * It carries the ids the Electron e2e workspace runner
   * (desktop_client/e2e_workspace_runner.py) polls to fail a create fast:
   * `#failure-view`, around its sentence `#error-message`, and -- named from
   * `#failure-view` as every error's details are -- the `#failure-view-details`
   * toggle and the `#failure-view-details-panel` holding the raw cause.
   */
  function failureNotice(
    workspaceName: string,
    failure: CreateAttemptFailure,
    request: CreateAttemptRequestSummary | null,
    logLines: readonly string[],
    retryUnavailableReason: string,
  ): m.Children {
    const platform = getPlatform();
    const { hasComputer, hasLocalProviders, hasAppUpdates } = platform.capabilities;
    const copy = failureCopy(
      workspaceName,
      failure,
      request,
      { hasComputer, hasLocalProviders, hasAppUpdates, gettingCurrent: platform.workspace.routes.gettingCurrent },
      retryUnavailableReason,
    );
    const discard = state.discard;
    if (discard?.phase === "removing") {
      return m("div", { class: `${NOTICE_COLUMN_CLASS} text-center` }, [
        m("p", { id: "discarding", class: "m-0" }, `Removing ${workspaceName || "the workspace"}…`),
      ]);
    }
    if (discard?.phase === "failed") {
      // The attempt is still there to be dealt with, so its ways forward
      // stand beside the report.
      return m(
        "div",
        { class: NOTICE_COLUMN_CLASS },
        m(CreateFailure, {
          id: "discard-failed",
          error: discard.error,
          actions: failureActions(copy, retryUnavailableReason),
        }),
      );
    }
    return m(
      "div",
      { class: NOTICE_COLUMN_CLASS },
      m(CreateFailure, {
        id: "failure-view",
        textId: "error-message",
        error: { message: copy.message, details: failureDetails(failure.error, logLines) },
        actions: failureActions(copy, retryUnavailableReason),
      }),
    );
  }

  /** An interrupted attempt: nothing failed outright, so it reads as a
   * warning the user answers -- or the discard it asked for, under way or
   * failed. */
  function interruptedNotice(workspaceName: string, retryUnavailableReason: string): m.Children {
    const discard = state.discard;
    if (discard?.phase === "removing") {
      return m("div", { class: `${NOTICE_COLUMN_CLASS} text-center` }, [
        m("p", { class: "m-0" }, interruptedLine(retryUnavailableReason)),
        m("p", { id: "discarding", class: "mt-4" }, `Removing what was left of ${workspaceName || "the workspace"}…`),
      ]);
    }
    if (discard?.phase === "failed") {
      // The attempt is still there to be dealt with, so the question it was
      // answering stands beside the report.
      return m(
        "div",
        { class: NOTICE_COLUMN_CLASS },
        m(CreateFailure, {
          id: "discard-failed",
          error: discard.error,
          actions: interruptedActions(retryUnavailableReason),
        }),
      );
    }
    return m(
      "div",
      { class: NOTICE_COLUMN_CLASS },
      m(CreateFailure, {
        id: "creation-interrupted",
        tone: "warn",
        isBugReportOffered: false,
        error: { message: interruptedLine(retryUnavailableReason), details: "" },
        actions: interruptedActions(retryUnavailableReason),
      }),
    );
  }

  /** A record-backed attempt with no live create behind it: the failure with its log tail, or the interrupted notice. */
  function recordStatus(record: NonNullable<CreateAttemptDetail["record"]>): m.Children {
    if (record.state === "failed") {
      const failure: CreateAttemptFailure = {
        error: record.error ?? "",
        errorKind: record.error_kind ?? "",
        quotaRefusal: record.quota_refusal ?? null,
        providerRemediation: record.provider_remediation ?? "",
      };
      return failureNotice(
        record.workspace_name,
        failure,
        record.request,
        record.log_tail,
        record.retry_unavailable_reason,
      );
    }
    return interruptedNotice(record.workspace_name, record.retry_unavailable_reason);
  }

  /** A live attempt: the build's progress, or its failure. */
  function liveStatus(live: NonNullable<CreateAttemptDetail["live"]>): m.Children {
    if (state.isFailed && state.failure !== null) {
      return failureNotice(live.workspace_name, state.failure, live.request, state.logLines, "");
    }
    const percent = state.progress.percentAt(Date.now(), state.isDone);
    // A wait of minutes is not "just a sec": the line says so plainly and the estimate stands under the bar.
    const isLongWait = !state.isDone && state.progress.isOverAMinuteLeft();
    // Only a first workspace is talked to here; a later one's heading already says what is being set up.
    const line = !live.is_first_workspace ? "" : isLongWait ? SETTING_UP_LONG_LINE : SETTING_UP_LINE;
    const hasLogs = getPlatform().capabilities.hasOperationLogs;
    const checklistItems = hasLogs ? null : state.checklist.itemsAt(Date.now());
    if (checklistItems !== null) {
      return m(
        "div",
        {
          id: "creating-progress",
          // The list is taller than the cover's one line. The cover takes this page's place when the workspace
          // answers, and the heading must not move as it does.
          class:
            `flex w-full flex-col items-center ${HANGING_STATUS_CLASS}` +
            (state.checklist.isIntroPlayed ? " create-intro" : ""),
        },
        settingUpStatus(line, percent, [createChecklist(checklistItems)]),
      );
    }
    return settingUpStatus(line, percent, [
      m("div", { class: "mt-4 flex items-center gap-6 type-body" }, [
        isLongWait
          ? m(
              "span",
              { id: "creating-remaining", class: "text-[color:var(--first-run-ink-muted)]" },
              state.progress.remainingText(),
            )
          : null,
        hasLogs
          ? m(
              "button",
              {
                type: "button",
                class: "first-run-link first-run-link--plain",
                onclick: () => {
                  state.isLogOpen = !state.isLogOpen;
                },
              },
              state.isLogOpen ? "Hide details" : "Show details",
            )
          : null,
      ]),
      hasLogs && state.isLogOpen
        ? m(
            "pre",
            {
              id: "logs",
              class:
                "mt-3 w-[min(720px,90vw)] type-helper font-mono bg-fill-subtle rounded-md p-3 max-h-[22vh] " +
                "overflow-y-auto text-left",
              // Opened at its end, then kept there only while the reader stays there: the
              // progress timer redraws several times a second, and pinning on every redraw
              // would undo any scroll up the moment it was made.
              oncreate: (vnode) => {
                state.isLogPinnedToEnd = true;
                state.pinnedLogLineCount = 0;
                pinLogToEnd(vnode.dom as HTMLElement);
              },
              onupdate: (vnode) => pinLogToEnd(vnode.dom as HTMLElement),
              onscroll: (event: Event) => {
                const element = event.target as HTMLElement;
                state.isLogPinnedToEnd =
                  element.scrollHeight - element.scrollTop - element.clientHeight <= LOG_PIN_SLACK_PX;
              },
            },
            state.logLines.join("\n"),
          )
        : null,
    ]);
  }

  /** Leave `state` behind: the page is being removed, or a later attempt is taking it over. */
  function stopWatching(): void {
    state.isStopped = true;
    state.watcher?.stop();
    if (state.progressTimer !== null) clearInterval(state.progressTimer);
    state.discardWait?.abort();
  }

  /** Show `createAttemptId`: fresh state, its detail, and (for a live attempt) the watcher. `isTryAgain` is the
   * user's "Try again": a page that is only loaded begins nothing, and shows a create that ended as it ended. */
  function loadAttempt(createAttemptId: string, isTryAgain: boolean): void {
    stopWatching();
    const own = freshState(createAttemptId);
    state = own;
    fetchCreateAttemptDetail(createAttemptId)
      .then((detail) => {
        // A later attempt took the page over while this read was in flight.
        if (state !== own) return;
        own.detail = detail;
        if (detail.kind === "live") {
          startWatching(isTryAgain);
        } else if (detail.kind === "gone") {
          getAppContext().shell.routeToHub();
        }
        m.redraw();
      })
      .catch(() => {
        if (state !== own) return;
        own.detail = { kind: "gone", live: null, record: null };
        getAppContext().shell.routeToHub();
      });
  }

  return {
    oninit(vnode) {
      loadAttempt(attemptIdOf(vnode), false);
    },
    onbeforeupdate(vnode) {
      const createAttemptId = attemptIdOf(vnode);
      if (createAttemptId !== state.createAttemptId) loadAttempt(createAttemptId, false);
    },
    onupdate() {
      syncSignInToRetry();
    },
    onremove() {
      stopWatching();
    },
    view() {
      const detail = state.detail;
      const status =
        detail === null || detail.kind === "gone"
          ? m("div", { class: "mt-12" }, m(Spinner, { size: "lg" }))
          : detail.kind === "record" && detail.record !== null
            ? recordStatus(detail.record)
            : detail.live !== null
              ? liveStatus(detail.live)
              : null;
      return firstRunWelcome({
        id: "creating",
        attemptId: state.createAttemptId,
        heading: detail === null || detail.kind === "gone" ? "" : headingFor(detail),
        status,
        overlays: state.isRetryFormOpen ? [retryForm()] : [],
      });
    },
  };
};
