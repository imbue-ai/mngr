// The sentences of a machine's pages: what a user is told when an operation
// fails, and what an agent is sent when its request is answered.
//
// A failure is worded from its `code`, here and nowhere else. An operation's
// refusal carries the code with a plain sentence of its own (`error`) and
// what latchkey said (`detail`); both go behind See details, under our
// sentence. A code this build does not know gets the general sentence of the
// action that failed.

import type { ErrorRemedy } from "../generated/ui";
import {
  NO_RESPONSE_SENTENCE,
  TextResponseBody,
  WINDOW_LOGIN_LAPSED_SENTENCE,
  errorCodeFromBody,
  fallbackErrorSentence,
  refusalDetailFromBody,
  remedyFromBody,
  responseDetails,
} from "../models/errors";
import type { RequestOutcome, UserFacingError } from "../models/errors";
import type { PublishedAuthorizationServer, RequestVerdictWord } from "../platform/machine/operations";
import type { ChatMessageFailureKind } from "../platform/workspace/chatMessages";
import type { GettingCurrent } from "../platform/workspace/routes";
import { DEFAULT_ACCOUNT, accountLabel } from "./accounts";
import { ownValue } from "./ownValue";

/** A failure of one of a machine's operations, as a page shows it. */
export interface MachineFailure {
  error: UserFacingError;
  /** The button that fixes it, when the app can run the fix. */
  remedy: ErrorRemedy | null;
  /** Whether it offers a bug report: not when the fix is the user's own. */
  isReportable: boolean;
  /** The code the refusal named itself by, or null when it named none. */
  code: string | null;
}

/** What a user was doing when an operation failed, which decides how the
 * failure reads. */
export interface FailedAction {
  /** The general sentence, for a failure this build cannot explain. */
  generalSentence: string;
  /** The sentences this action words in its own way, by code. */
  sentenceByCode?: Readonly<Record<string, string>>;
  /** The remedies a code asks for when it is this action that failed. */
  remedyByCode?: Readonly<Record<string, ErrorRemedy>>;
  /** The sentence for a request nobody answered, when it is not the common one. */
  noResponseSentence?: string;
  /** Whether the action takes access away, so that one its machine did not
   * confirm leaves that access in doubt. */
  isTakingAway?: boolean;
}

const MACHINE_NEWER_SENTENCE =
  "This workspace's machine was set up by a newer Imbue Studio. Update Imbue Studio to manage its permissions here.";
const MACHINE_NEWER_SENTENCE_ON_A_PAGE =
  "This workspace's machine was set up by a newer Imbue Studio. Reload this page to manage its permissions here.";

/** The code of a change that did not reach a machine whose only path crosses
 * the workspace's own container, which may have dropped it. */
const MACHINE_NOT_REACHED_CODE = "MACHINE_NOT_REACHED";

const ON_A_COMPUTER = "Imbue Studio on a computer";

const DESKTOP_EGRESS_UNSUPPORTED_SENTENCE = "This workspace can't send its requests through this computer any more.";

/** Said of a workspace whose host the backend does not know: discovery has
 * not placed it yet, or it is gone, and the backend cannot tell which. */
const WORKSPACE_NOT_LOCATED_FOR_CHANGE_SENTENCE =
  "Imbue Studio hasn't located the machine this workspace runs on yet, so the change wasn't saved. " +
  "Try again in a moment.";
const WORKSPACE_NOT_LOCATED_FOR_APPROVAL_SENTENCE =
  "Imbue Studio is still finding the machine this workspace runs on. *Wait a moment, then approve again.*";

/** What each code reads as, whatever the user was doing. */
const SENTENCE_BY_CODE: Readonly<Record<string, string>> = {
  UPSTREAM_UNREACHABLE: "Couldn't reach this workspace's machine. Make sure it's running, then try again.",
  UPSTREAM_TIMEOUT: "This workspace's machine took too long to answer. Try again in a moment.",
  NOT_AUTHENTICATED: WINDOW_LOGIN_LAPSED_SENTENCE,
  POLICY_FORMAT_NEWER: MACHINE_NEWER_SENTENCE,
  POLICY_FORMAT_OLD:
    "This workspace's permissions are still being brought up to date. Try again in a moment.",
  PERMISSION_SERVICE_NOT_RUNNING:
    "Imbue Studio's permission service isn't running, so this couldn't be saved. *Restart Imbue Studio and try " +
    "again.* If this persists, report a bug.",
  ACCOUNT_NOT_STORED: "That account isn't connected to this workspace any more. Connect it again first.",
  INVALID_ROUTE: DESKTOP_EGRESS_UNSUPPORTED_SENTENCE,
  // What a client that reaches a machine through the workspace's share
  // address refuses with, where it has no answer of the machine's to give.
  NO_MACHINE_ORIGIN:
    "This workspace's permissions can't be reached from here yet. Update the workspace, and make sure it has web " +
    "access, then try again.",
  NO_SIGNING_KEY:
    "Imbue Studio couldn't read this workspace's key from your account, so its permissions can't be managed from " +
    `here. If your account is locked, unlock it and try again. Otherwise, manage them from ${ON_A_COMPUTER}.`,
  NO_ANSWER_KEY:
    `This workspace's permissions can't be managed from here yet. Open it in ${ON_A_COMPUTER} and manage them there.`,
  [MACHINE_NOT_REACHED_CODE]: "Couldn't reach this workspace's machine. Make sure the workspace is running, then try again.",
  MACHINE_ANSWER_UNVERIFIED:
    "An answer came that Imbue Studio couldn't verify as this workspace's machine's, so it wasn't used. Open the " +
    `workspace once in ${ON_A_COMPUTER}, then try again.`,
  OPERATION_NOT_SERVED:
    "This workspace has to be updated before this can be done: updating it also updates its machine software. " +
    "Update it under Updates in this workspace's settings, then try again.",
  // What a machine's signed listener refuses a request with.
  WEB_ACCESS_CLOSED:
    `This workspace has no web access right now. Turn it on from ${ON_A_COMPUTER}, then try again.`,
  SIGNATURE_REFUSED:
    `This workspace's machine didn't accept the key your account holds for it. Open the workspace once in ${ON_A_COMPUTER}, ` +
    "then try again.",
  CLOCK_REFUSED:
    "This device's clock is too far from the clock of this workspace's machine. Check this device's date and time, " +
    "then try again.",
  // What a client whose sign-in runs in a browser it is lent refuses with,
  // where it has no browser to show or lost the one it had.
  SANDBOX_UNAVAILABLE:
    "Imbue Studio couldn't start a sign-in browser just now. Try again in a moment, or connect this service from " +
    `${ON_A_COMPUTER}.`,
  SANDBOX_LIMIT:
    "Your account has opened as many sign-in browsers as it can for now. Try again later, or connect this service " +
    `from ${ON_A_COMPUTER}.`,
  SANDBOX_NOT_REACHED: "The sign-in browser stopped answering. Try again.",
  SANDBOX_EXPIRED: "The sign-in browser's time ran out before the sign-in finished, so nothing was stored. Start over to sign in.",
};

/** What a code reads as in a page a server serves, where it differs: such a
 * page gets current by being loaded again, and has no app to update. */
const SENTENCE_BY_CODE_ON_A_PAGE: Readonly<Record<string, string>> = {
  POLICY_FORMAT_NEWER: MACHINE_NEWER_SENTENCE_ON_A_PAGE,
};

/** The codes that say of a machine what another code says, for an action
 * that words the other in its own way: nothing reached the machine. */
const CODE_WORDED_AS: Readonly<Record<string, string>> = {
  [MACHINE_NOT_REACHED_CODE]: "UPSTREAM_UNREACHABLE",
};

/** The remedy a code asks for by itself, whatever its answer says. */
const REMEDY_BY_CODE: Readonly<Record<string, ErrorRemedy>> = {
  NOT_AUTHENTICATED: "RESTART_APP",
  POLICY_FORMAT_NEWER: "UPDATE_APP",
  PERMISSION_SERVICE_NOT_RUNNING: "RESTART_APP",
};

/** The codes a change can end in without its machine having confirmed it, on
 * a path the workspace's own container carries. The container can drop the
 * request, answer it itself, stop naming the address its machine is reached
 * at, or have the machine's signed listener refuse a copy of the request: a
 * refusal outside the envelope is signed for any request that carried a
 * signature, so none of them says the machine was asked. */
const CHANGE_UNCONFIRMED_CODES: readonly string[] = [
  MACHINE_NOT_REACHED_CODE,
  "MACHINE_ANSWER_UNVERIFIED",
  "NO_MACHINE_ORIGIN",
  "WEB_ACCESS_CLOSED",
  "SIGNATURE_REFUSED",
  "CLOCK_REFUSED",
  "KEY_UNKNOWN",
  "BAD_ENVELOPE",
  "BODY_TOO_LARGE",
];

/** Whether a refusal's code leaves in doubt that its machine carried the
 * change out. */
export function isChangeUnconfirmedCode(code: string | null): boolean {
  return code !== null && CHANGE_UNCONFIRMED_CODES.includes(code);
}

/** The codes that give no answer of a machine's to what it was asked, on a
 * path that reaches it through the workspace's share address. Such a refusal
 * says nothing of what was asked for. */
const MACHINE_NOT_ASKED_CODES: ReadonlySet<string> = new Set([
  "NO_SIGNING_KEY",
  "NO_ANSWER_KEY",
  "OPERATION_NOT_SERVED",
  ...CHANGE_UNCONFIRMED_CODES,
]);

/** The codes whose fix is the user's own, so no bug report is offered. */
const NOT_A_BUG_CODES: ReadonlySet<string> = new Set([
  "UPSTREAM_UNREACHABLE",
  "UPSTREAM_TIMEOUT",
  "NOT_AUTHENTICATED",
  "POLICY_FORMAT_NEWER",
  "POLICY_FORMAT_OLD",
  "ACCOUNT_NOT_STORED",
  "CREDENTIALS_REFUSED",
  "CREDENTIALS_UNUSABLE",
  "SIGN_IN_FAILED",
  "SIGN_IN_ACCOUNT_UNKNOWN",
  "UNKNOWN_REQUEST",
  "REQUEST_RESOLVED",
  "WORKSPACE_NOT_LOCATED",
  "NO_MACHINE_ORIGIN",
  "NO_SIGNING_KEY",
  "NO_ANSWER_KEY",
  MACHINE_NOT_REACHED_CODE,
  "OPERATION_NOT_SERVED",
  "WEB_ACCESS_CLOSED",
  "CLOCK_REFUSED",
  "SANDBOX_LIMIT",
  "SANDBOX_EXPIRED",
]);

/** The sentence the backend worded a failure of its own with; "" for a
 * failure something else answered, and for one that carries no sentence. */
function backendSentenceOf(outcome: RequestOutcome): string {
  const body = outcome.body;
  if (outcome.answeredBy === "upstream" || body === null || body instanceof TextResponseBody) return "";
  return typeof body.error === "string" ? body.error : "";
}

/** The failure of `action` that `outcome` is.
 *
 * A refusal with no code is the backend's own account of why it could not
 * carry the request out (the machine is still being located, a newer app set
 * it up), and its `error` is a sentence the backend wrote for the user, as on
 * every route of the backend that words its own failures.
 *
 * `gettingCurrent` is how the client the failure is shown in gets current
 * (`routes.gettingCurrent`): a page a server serves is told to reload where
 * an installed app is told to update, and is offered no update of an app. */
export function machineFailure(
  action: FailedAction,
  outcome: RequestOutcome,
  gettingCurrent: GettingCurrent = "UPDATE_APP",
): MachineFailure {
  if (outcome.status === 0)
    return {
      error: { message: action.noResponseSentence ?? NO_RESPONSE_SENTENCE, details: responseDetails(outcome) },
      remedy: null,
      isReportable: false,
      code: null,
    };
  const code = errorCodeFromBody(outcome.body);
  const namedRemedy = remedyFromBody(outcome.body);
  if (code === null) {
    const backendSentence = backendSentenceOf(outcome);
    const detail = refusalDetailFromBody(outcome.body);
    return {
      error:
        backendSentence === ""
          ? { message: action.generalSentence, details: responseDetails(outcome) }
          : {
              message: backendSentence,
              details: responseDetails({ status: outcome.status, body: detail ? { detail } : null }),
            },
      remedy: namedRemedy,
      isReportable: namedRemedy !== "UPDATE_APP",
      code: null,
    };
  }
  const isOnAPage = gettingCurrent === "RELOAD_PAGE";
  const wordedAs = ownValue(CODE_WORDED_AS, code);
  const ownSentence =
    ownValue(action.sentenceByCode ?? {}, code) ??
    (wordedAs === undefined ? undefined : ownValue(action.sentenceByCode ?? {}, wordedAs));
  const commonSentence =
    (isOnAPage ? ownValue(SENTENCE_BY_CODE_ON_A_PAGE, code) : undefined) ?? ownValue(SENTENCE_BY_CODE, code);
  const remedy = ownValue(action.remedyByCode ?? {}, code) ?? ownValue(REMEDY_BY_CODE, code) ?? namedRemedy;
  return {
    error: {
      message: ownSentence ?? commonSentence ?? action.generalSentence,
      details: responseDetails(outcome),
    },
    remedy: isOnAPage && remedy === "UPDATE_APP" ? null : remedy,
    isReportable: !NOT_A_BUG_CODES.has(code),
    code,
  };
}

/** What latchkey itself said of a refusal, or "" when it said nothing. */
export function latchkeyDetailOf(outcome: RequestOutcome): string {
  return refusalDetailFromBody(outcome.body);
}

const MACHINE_READ_FAILED_SENTENCE =
  "Imbue Studio couldn't get this workspace's permissions from its machine. Try again in a moment.";
const MACHINE_CHANGE_FAILED_SENTENCE = "Imbue Studio couldn't apply that change to the workspace. Try again.";

/** Reading a workspace's permissions. A store that cannot be used reads as
 * one that can't be read only here: a write it refused reads as that write's
 * own sentence. */
export const LOAD_PERMISSIONS: FailedAction = {
  generalSentence: fallbackErrorSentence("Permissions can't be loaded right now"),
  sentenceByCode: {
    UPSTREAM_UNREACHABLE: MACHINE_READ_FAILED_SENTENCE,
    UPSTREAM_TIMEOUT: MACHINE_READ_FAILED_SENTENCE,
    STORE_UNAVAILABLE: "Imbue Studio can't read this workspace's connections right now. Try again in a moment.",
    PERMISSION_SERVICE_NOT_RUNNING:
      "Imbue Studio's permission service isn't running, so this workspace's permissions can't be shown. " +
      "*Restart Imbue Studio and try again.* If this persists, report a bug.",
    WORKSPACE_NOT_LOCATED: "Permissions can't be loaded right now. Try again in a moment.",
  },
};

/** Why this computer's gateway serves no agent, by the word its doorway
 * names the reason with (`AgentListenerReason` in libs/doorway/src/status.ts). */
const GATEWAY_NOT_RUNNING_SENTENCE_BY_REASON: Readonly<Record<string, string>> = {
  INVALID_KEY: "The key that protects this computer's credentials can't be used.",
  CURL_NOT_FOUND: "It needs curl, which isn't installed on this computer.",
  INSECURE_FILE_PERMISSIONS: "The files that hold this computer's credentials can be read by other users.",
  DATA_FORMAT_UNSUPPORTED: "This computer's credentials are stored in a format this Imbue Studio can't read.",
  STORE_UNREADABLE: "This computer's stored credentials couldn't be read.",
  EXTENSION_START_FAILED: "One of its parts couldn't be started.",
  UNEXPECTED_ERROR: "It failed while starting.",
  KEY_MISSING: "The key that protects this computer's credentials is missing.",
  PASSWORD_MISSING: "It was started without the password agents reach it with.",
  LISTEN_ADDRESS_MISSING: "It was started without an address to listen on.",
  LISTEN_FAILED: "It couldn't open the port agents reach it on.",
};

const GATEWAY_NOT_RUNNING_GENERAL_SENTENCE = "Imbue Studio can't tell why.";

/** A notice a page shows beside what it still draws. */
export interface MachineNotice {
  error: UserFacingError;
  /** The button that fixes it, where the client it is shown in can run the fix. */
  remedy: ErrorRemedy | null;
}

/** What the permissions tab of a workspace on the user's own computer says
 * when that computer's gateway serves no agent. `reason` is the doorway's
 * word for why; one this build does not know, or none, reads as the general
 * sentence. `isThisComputer` is whether the page is drawn on that computer:
 * a client with no computer names it as the one the workspace runs on, and
 * can restart nothing there. */
export function gatewayNotRunningNotice(reason: string | null, isThisComputer = true): MachineNotice {
  const details = reason === null ? "" : `Agent listener not serving: ${reason}`;
  if (!isThisComputer)
    return {
      error: {
        message:
          "The gateway of the computer this workspace runs on isn't running, so this workspace's agents can't use " +
          "their permissions. *Restart Imbue Studio on that computer.*",
        details,
      },
      remedy: null,
    };
  const why =
    (reason === null ? undefined : ownValue(GATEWAY_NOT_RUNNING_SENTENCE_BY_REASON, reason)) ??
    GATEWAY_NOT_RUNNING_GENERAL_SENTENCE;
  return {
    error: {
      message:
        "This computer's gateway isn't running, so this workspace's agents can't use their permissions. " +
        `${why} *Restart Imbue Studio.* If this persists, report a bug.`,
      details,
    },
    remedy: "RESTART_APP",
  };
}

const NOT_CONFIRMED_SENTENCE =
  "This workspace's machine didn't confirm that change, so agents may still have this access. Try again, or stop " +
  "the workspace to cut their access off now.";

/** A change that takes access away, worded for the ways it fails that leave
 * the access in doubt: its machine did not confirm it, on a path the
 * workspace's own container carries. */
export function takingAwayAction(action: FailedAction): FailedAction {
  return {
    ...action,
    sentenceByCode: {
      ...action.sentenceByCode,
      ...Object.fromEntries(CHANGE_UNCONFIRMED_CODES.map((code) => [code, NOT_CONFIRMED_SENTENCE])),
    },
    isTakingAway: true,
  };
}

export const STOP_WORKSPACE_FAILED = "Imbue Studio couldn't stop the workspace";

/** A switch or a button of the tab that changes what the machine holds. */
export const SAVE_CHANGE: FailedAction = {
  generalSentence: fallbackErrorSentence("Imbue Studio couldn't save that change"),
  sentenceByCode: {
    UPSTREAM_UNREACHABLE: MACHINE_CHANGE_FAILED_SENTENCE,
    UPSTREAM_TIMEOUT: MACHINE_CHANGE_FAILED_SENTENCE,
    WORKSPACE_NOT_LOCATED: WORKSPACE_NOT_LOCATED_FOR_CHANGE_SENTENCE,
  },
};

/** Turning a grant for a computer's own feature, or for the Studio API, on
 * or off. One the policy no longer defines cannot be turned back on: only
 * the agent asking again brings it back, so the page offers to ask it. */
export const SET_OWN_PERMISSION: FailedAction = {
  ...SAVE_CHANGE,
  sentenceByCode: {
    ...SAVE_CHANGE.sentenceByCode,
    NOT_FOUND: "Imbue Studio no longer knows what this permission covers.",
  },
  remedyByCode: { NOT_FOUND: "ASK_AGENT" },
};

/** Taking back this computer's agreement to send a service's requests out,
 * once the machine's route no longer names this computer. The route is set
 * by then, and an agreement lets nothing through by itself. */
export const WITHDRAW_ROUTE_AGREEMENT: FailedAction = agreementNotWithdrawnAction(
  "The route was saved, and this service's requests no longer leave from this computer. Imbue Studio couldn't " +
    "take back this computer's agreement to send them, which the next change to the route does.",
);

/** Every way the withdrawal fails reads as `sentence`: the common sentences
 * say a change was not saved or is worth trying again, and the route was
 * saved and needs nothing tried. */
function agreementNotWithdrawnAction(sentence: string): FailedAction {
  return {
    generalSentence: sentence,
    sentenceByCode: {
      UPSTREAM_UNREACHABLE: sentence,
      UPSTREAM_TIMEOUT: sentence,
      PERMISSION_SERVICE_NOT_RUNNING: sentence,
      POLICY_FORMAT_OLD: sentence,
      WORKSPACE_NOT_LOCATED: sentence,
    },
    noResponseSentence: sentence,
  };
}

export function revokeAllAction(serviceLabel: string): FailedAction {
  return {
    ...SAVE_CHANGE,
    generalSentence: fallbackErrorSentence(`Imbue Studio couldn't turn off ${serviceLabel}`),
  };
}

export function disconnectAction(accountLabel: string, serviceLabel: string): FailedAction {
  return {
    generalSentence: fallbackErrorSentence(`Imbue Studio couldn't disconnect ${accountLabel} from ${serviceLabel}`),
    sentenceByCode: { WORKSPACE_NOT_LOCATED: WORKSPACE_NOT_LOCATED_FOR_CHANGE_SENTENCE },
  };
}

export const SHARE_PATH: FailedAction = {
  generalSentence: fallbackErrorSentence("Imbue Studio couldn't share that folder"),
  sentenceByCode: {
    WORKSPACE_NOT_LOCATED:
      "Imbue Studio hasn't located the machine this workspace runs on yet, so the folder wasn't shared. " +
      "Try again in a moment.",
  },
};

export const STOP_SHARING_PATH: FailedAction = {
  generalSentence: "Imbue Studio couldn't stop sharing that folder -- agents can still reach it. Try again.",
  sentenceByCode: { WORKSPACE_NOT_LOCATED: WORKSPACE_NOT_LOCATED_FOR_CHANGE_SENTENCE },
};

/** How a strict sign-in words a consent screen left with some of the
 * asked-for access unticked. */
const SCOPES_NOT_GRANTED_MARKER = "did not grant all the permissions it asked for";

/** Whether a failed sign-in's reason says the user granted less access than
 * the service asked for: the one cause they can fix on the spot. */
export function isScopesNotGrantedFailure(detail: string): boolean {
  return detail.includes(SCOPES_NOT_GRANTED_MARKER);
}

/** A sign-in that finished without it being known which account it stored:
 * the user signed in to an account the service already had. */
function signInAccountUnknownSentence(serviceLabel: string, whatNext: string): string {
  return `Could not tell which ${serviceLabel} account was signed in, ${whatNext}`;
}

/** A browser sign-in from Add connection. `detail` is latchkey's reason for
 * a sign-in that failed. */
export function signInAction(serviceLabel: string, detail: string): FailedAction {
  const signInFailed = isScopesNotGrantedFailure(detail)
    ? `${serviceLabel} wasn't given all the access this needs.`
    : `Imbue Studio couldn't finish signing in to ${serviceLabel}.`;
  const notConnected = `Imbue Studio couldn't connect ${serviceLabel} to this workspace. Try again.`;
  return {
    generalSentence: fallbackErrorSentence("Imbue Studio couldn't finish signing in"),
    sentenceByCode: {
      SIGN_IN_FAILED: signInFailed,
      SIGN_IN_ACCOUNT_UNKNOWN: signInAccountUnknownSentence(
        serviceLabel,
        "so no account was added. Try again and sign in to the account you want to add.",
      ),
      BUNDLE_UNREADABLE: notConnected,
      UPSTREAM_UNREACHABLE: notConnected,
      UPSTREAM_TIMEOUT: notConnected,
      WORKSPACE_NOT_LOCATED: WORKSPACE_NOT_LOCATED_FOR_CHANGE_SENTENCE,
    },
  };
}

/** What the layer of a sign-in says while the login page is one the person
 * opens in a tab of the browser they are in
 * (specs/web-own-browser-sign-in/spec.md, section 4.8). */
export const OWN_BROWSER_PREPARING_SENTENCE = "Preparing your sign-in";
export const OWN_BROWSER_OPENED_SENTENCE = "Finish signing in in the other tab. This page continues by itself.";
export const OWN_BROWSER_OPEN_AGAIN_LABEL = "Open the sign-in tab again";
export const OWN_BROWSER_NOTICE =
  "You sign in in your own browser. Imbue finishes the sign-in on a machine it runs on Modal, which is shut down " +
  "when you are done.";

export function ownBrowserSentence(serviceLabel: string): string {
  return `Sign in to ${serviceLabel} in a new tab of this browser.`;
}

export function ownBrowserOpenLabel(serviceLabel: string): string {
  return `Continue to ${serviceLabel}`;
}

/** A sign-in that runs in a browser the page shows, as the layer that shows
 * it words a step that failed. `detail` is latchkey's reason for a sign-in
 * that failed. */
export function shownSignInAction(serviceLabel: string, detail: string): FailedAction {
  const signInFailed = isScopesNotGrantedFailure(detail)
    ? `${serviceLabel} wasn't given all the access this needs. Try again, and allow everything on ${serviceLabel}'s ` +
      "sign-in page."
    : `Signing in to ${serviceLabel} didn't finish. Try again.`;
  const notDelivered =
    `You're signed in to ${serviceLabel}, but Imbue Studio couldn't hand the sign-in to this workspace. Try again.`;
  return {
    generalSentence: fallbackErrorSentence(`Imbue Studio couldn't finish signing in to ${serviceLabel}`),
    sentenceByCode: {
      SIGN_IN_FAILED: signInFailed,
      BUNDLE_UNREADABLE: notDelivered,
      UPSTREAM_UNREACHABLE: notDelivered,
      UPSTREAM_TIMEOUT: notDelivered,
    },
  };
}

function credentialsUnusableSentence(serviceLabel: string, whatNext: string): string {
  return (
    `${serviceLabel} did not accept those credentials. They may be mistyped or no longer valid (revoked, ` +
    `rotated or expired), or Imbue Studio could not reach ${serviceLabel} to check them. ${whatNext}`
  );
}

/** Typed credentials from Add connection. */
export function storeCredentialsAction(serviceLabel: string): FailedAction {
  return {
    generalSentence: fallbackErrorSentence("Imbue Studio couldn't store those credentials"),
    sentenceByCode: {
      CREDENTIALS_REFUSED: `Imbue Studio couldn't store those ${serviceLabel} credentials. Check them and try again.`,
      CREDENTIALS_UNUSABLE: credentialsUnusableSentence(serviceLabel, "Correct them if needed and try again."),
      WORKSPACE_NOT_LOCATED: WORKSPACE_NOT_LOCATED_FOR_CHANGE_SENTENCE,
    },
  };
}

export function accountNameMissingSentence(serviceLabel: string): string {
  return `Enter a name for the new ${serviceLabel} account.`;
}

const APPROVAL_FAILED_SENTENCE = "Something went wrong approving this request. Try again. If this persists, report a bug.";

const APPROVE_NO_RESPONSE_SENTENCE = "Imbue Studio didn't respond just now. Approve again in a moment.";

/** A step of an approval that nothing on screen could have caused to fail. */
export const APPROVE_REQUEST: FailedAction = {
  generalSentence: APPROVAL_FAILED_SENTENCE,
  sentenceByCode: { WORKSPACE_NOT_LOCATED: WORKSPACE_NOT_LOCATED_FOR_APPROVAL_SENTENCE },
  noResponseSentence: APPROVE_NO_RESPONSE_SENTENCE,
};

const ALREADY_ANSWERED_SENTENCE = "This request was already answered.";

/** Recording the verdict of a request, which is the whole of a denial and
 * the last step of an approval. */
export const RESOLVE_REQUEST: FailedAction = {
  generalSentence: fallbackErrorSentence("Imbue Studio couldn't answer this request"),
  // A request that is no longer pending has its verdict, given somewhere else.
  sentenceByCode: { UNKNOWN_REQUEST: ALREADY_ANSWERED_SENTENCE, REQUEST_RESOLVED: ALREADY_ANSWERED_SENTENCE },
  noResponseSentence: APPROVE_NO_RESPONSE_SENTENCE,
};

/** The one change in which a machine that keeps its requests writes a grant
 * and records its verdict, worded as the grant `grantAction` is with what
 * recording a verdict adds. */
export function grantWithVerdictAction(grantAction: FailedAction): FailedAction {
  return {
    ...grantAction,
    sentenceByCode: {
      ...RESOLVE_REQUEST.sentenceByCode,
      INVALID_ROUTE: PROXY_NO_LONGER_SUPPORTED_SENTENCE,
      ...grantAction.sentenceByCode,
    },
  };
}

/** A notice a page raises over whatever is on screen once a request's dialog has closed. */
export interface ClosedRequestNotice {
  title: string;
  message: string;
}

/** Said when another client gave a request its verdict first. */
export function alreadyResolvedNotice(verdict: RequestVerdictWord): ClosedRequestNotice {
  return {
    title: "Already answered",
    message:
      verdict === "GRANTED"
        ? "This request was already approved from another window or device, so your answer changed nothing."
        : "This request was already denied from another window or device, so your answer changed nothing.",
  };
}

/** The kinds of request whose grant the workspace's Permissions draws a switch for. */
const REQUEST_KINDS_WITH_A_SWITCH: ReadonlySet<string> = new Set(["file-sharing", "remote-execution", "workspace"]);

/** Where the grant of a request of one kind is turned off again, led by a
 * space, and nothing for a kind the workspace's Permissions has no switch for. */
function turnOffHereSentence(kind: string): string {
  return REQUEST_KINDS_WITH_A_SWITCH.has(kind) ? " You can turn it off in the workspace's Permissions." : "";
}

/** Said when this computer approved a request for a feature of its own that
 * another client had denied first. The grant is this computer's own, so it
 * stands whichever verdict the machine keeps. */
export function deniedElsewhereGrantedHereNotice(kind: string): ClosedRequestNotice {
  return {
    title: "Already denied elsewhere",
    message:
      "This request was already denied from another window or device. Your approval still turned the permission on " +
      `for this computer.${turnOffHereSentence(kind)}`,
  };
}

/** Said when an approval of a request for a third-party service had
 * connected an account before another client's denial was found. Nothing
 * was granted, and the account stays. */
export const DENIED_ELSEWHERE_ACCOUNT_CONNECTED_NOTICE: ClosedRequestNotice = {
  title: "Already denied elsewhere",
  message:
    "This request was already denied from another window or device, so nothing was granted. The account you " +
    "connected stays connected to this workspace. You can disconnect it in the workspace's Permissions.",
};

/** Why an approval of a request of one kind for this computer's own feature
 * was not recorded on the machine, with what stands all the same: the grant
 * this computer wrote before the machine was asked. */
export function withGrantOnThisComputer(error: UserFacingError, kind: string): UserFacingError {
  return {
    ...error,
    message: `${error.message} The permission is already on for this computer.${turnOffHereSentence(kind)}`,
  };
}

function agentNotToldSentence(answer: string, reason: ChatMessageFailureKind): string {
  switch (reason) {
    case "CHAT_NOT_FOUND":
      return `Your ${answer} was saved. The chat that asked for it no longer exists, so there was no agent to tell.`;
    case "NOT_REACHED":
      return (
        `Your ${answer} was saved, but Imbue Studio couldn't reach the workspace to tell the agent. The request's ` +
        "card in the chat shows your answer once the workspace is open. If the agent is still waiting, tell it yourself."
      );
    case "NOT_TAKEN":
      return `Your ${answer} was saved, but the agent couldn't be told. If it's still waiting, tell it yourself.`;
  }
}

/** Said when a verdict was recorded and its notice did not get to the chat
 * of the agent that asked, worded by why it did not. */
export function agentNotToldNotice(verdict: RequestVerdictWord, reason: ChatMessageFailureKind): ClosedRequestNotice {
  const answer = verdict === "GRANTED" ? "approval" : "denial";
  return { title: "Couldn't tell the agent", message: agentNotToldSentence(answer, reason) };
}

const DENIAL_STILL_WAITING = "so the request is still waiting";
const DENIAL_MACHINE_UNREACHED_SENTENCE =
  `Imbue Studio couldn't reach this workspace's machine to record that denial, ${DENIAL_STILL_WAITING}. ` +
  "Make sure it's running, then deny it again.";

/** Recording a denial whose dialog closed before the verdict was answered. */
export const DENY_REQUEST: FailedAction = {
  generalSentence:
    `Imbue Studio couldn't record that denial, ${DENIAL_STILL_WAITING}. Deny it again. ` +
    "If this persists, report a bug.",
  sentenceByCode: {
    UPSTREAM_UNREACHABLE: DENIAL_MACHINE_UNREACHED_SENTENCE,
    UPSTREAM_TIMEOUT: DENIAL_MACHINE_UNREACHED_SENTENCE,
  },
  noResponseSentence: `Imbue Studio didn't respond just now, ${DENIAL_STILL_WAITING}. Deny it again in a moment.`,
};

export const DENIAL_NOT_RECORDED_TITLE = "Couldn't deny the request";

/** Said in the dialog of a request that names other computers than this one. */
export const OTHER_COMPUTER_REQUEST_HEADING = "This request is for another computer";

/** Said in the dialog of a request for a computer's own feature, on a client
 * with no computer: none of what it asks for is this client's to give. */
export const COMPUTER_REQUEST_HEADING = "This request is for one of your computers";

export function computerRequestSentence(deviceIds: readonly string[]): string {
  const named = deviceIds.length === 0 ? "" : ` (${deviceIds.join(", ")})`;
  return (
    `It asks for something on a computer of yours${named}, which can't be granted from here. ` +
    `Approve it from Imbue Studio on the computer it is for, or deny it here.`
  );
}

export function otherComputerRequestSentence(deviceIds: readonly string[]): string {
  const named = deviceIds.length === 0 ? "" : ` (${deviceIds.join(", ")})`;
  return `It asks for something on another of your computers${named}. Approve it from Imbue Studio on that computer, or deny it here.`;
}

/** The browser sign-in an approval runs. */
export function approvalSignInAction(serviceLabel: string, detail: string): FailedAction {
  const signInFailed = isScopesNotGrantedFailure(detail)
    ? `${serviceLabel} wasn't given all the access this needs. Approve again and allow everything ` +
      `on ${serviceLabel}'s sign-in page.`
    : `Signing in to ${serviceLabel} didn't finish, so nothing was granted. *Try approving again* -- a ` +
      "sign-in window will open.";
  return {
    ...APPROVE_REQUEST,
    sentenceByCode: {
      ...APPROVE_REQUEST.sentenceByCode,
      SIGN_IN_FAILED: signInFailed,
      SIGN_IN_ACCOUNT_UNKNOWN: signInAccountUnknownSentence(
        serviceLabel,
        "so the permission was not granted. *Try approving again and picking the account explicitly.*",
      ),
      BUNDLE_UNREADABLE: machineGrantFailedSentence(serviceLabel),
      UPSTREAM_UNREACHABLE: machineGrantFailedSentence(serviceLabel),
      UPSTREAM_TIMEOUT: machineGrantFailedSentence(serviceLabel),
    },
  };
}

/** An approval's sign-in stored another account than the one the request is for. */
export function signedInAsAnotherAccountSentence(
  serviceLabel: string,
  signedInAccount: string,
  requestedAccount: string,
): string {
  const signedIn = accountLabel(signedInAccount);
  const requested = accountLabel(requestedAccount);
  return (
    `You signed in to ${serviceLabel} as ${signedIn}, but this request is for ${requested}. ` +
    `*Approve again and sign in as ${requested}*, or choose ${signedIn} to grant that instead.`
  );
}

function machineGrantFailedSentence(serviceLabel: string): string {
  return (
    `Imbue Studio couldn't apply this permission to the workspace, so the agent can't use ` +
    `${serviceLabel} yet. The request is still waiting -- try approving again.`
  );
}

/** Ending the browser sign-in an approval, or Add connection, waits on. */
export const CANCEL_SIGN_IN: FailedAction = {
  generalSentence: fallbackErrorSentence("Imbue Studio couldn't cancel the sign-in"),
};

/** The grant an approval writes. */
export function approvalGrantAction(serviceLabel: string): FailedAction {
  return {
    ...APPROVE_REQUEST,
    generalSentence: "Imbue Studio couldn't save this permission just now. *Try approving again in a moment.*",
    sentenceByCode: {
      ...APPROVE_REQUEST.sentenceByCode,
      UPSTREAM_UNREACHABLE: machineGrantFailedSentence(serviceLabel),
      UPSTREAM_TIMEOUT: machineGrantFailedSentence(serviceLabel),
    },
  };
}

export const PROXY_NO_LONGER_SUPPORTED_SENTENCE =
  'This workspace can\'t send its requests through this computer any more. Turn off "Proxy through my desktop" ' +
  "and approve again.";

/** The route an approval sets for a request that asked for a proxy. */
export function approvalRouteAction(serviceLabel: string): FailedAction {
  return {
    ...APPROVE_REQUEST,
    generalSentence:
      `Imbue Studio couldn't send ${serviceLabel}'s requests through this computer, so nothing was ` +
      'approved yet. Try again, or turn off "Proxy through my desktop" and approve without it.',
    sentenceByCode: { ...APPROVE_REQUEST.sentenceByCode, INVALID_ROUTE: PROXY_NO_LONGER_SUPPORTED_SENTENCE },
  };
}

/** What the credential form says of typed values the machine would not
 * store, or that the service did not accept. */
export function typedCredentialsRejectedSentence(serviceLabel: string, code: string | null): string | null {
  if (code === "CREDENTIALS_REFUSED")
    return `Imbue Studio couldn't store those ${serviceLabel} credentials. *Check them and approve again.*`;
  if (code === "CREDENTIALS_UNUSABLE")
    return credentialsUnusableSentence(serviceLabel, "Correct them if needed and approve again.");
  return null;
}

export function incompleteCredentialsSentence(serviceLabel: string, blankLabels: readonly string[]): string {
  return (
    `The ${serviceLabel} credentials are incomplete: no value was supplied for: ${blankLabels.join(", ")}. ` +
    "Fill them in and approve again."
  );
}

/** Registering the service a `custom-service` request names. */
export function connectionSetupAction(domain: string): FailedAction {
  return {
    ...APPROVE_REQUEST,
    generalSentence: `Imbue Studio couldn't set up the connection to ${domain}. Try again. If this persists, report a bug.`,
  };
}

/** The browser sign-in an approval of a `custom-service` request runs. */
export function customServiceSignInAction(domain: string): FailedAction {
  const notSignedIn = `Could not sign in to ${domain}, so the connection was not granted. You can try approving again.`;
  return {
    ...APPROVE_REQUEST,
    generalSentence: notSignedIn,
    sentenceByCode: {
      ...APPROVE_REQUEST.sentenceByCode,
      SIGN_IN_FAILED: notSignedIn,
      BUNDLE_UNREADABLE: customServiceNotTakenSentence(domain),
      UPSTREAM_UNREACHABLE: customServiceNotTakenSentence(domain),
      UPSTREAM_TIMEOUT: customServiceNotTakenSentence(domain),
    },
  };
}

function customServiceNotTakenSentence(domain: string): string {
  return `Connected to ${domain} here, but the workspace didn't take the change. Try approving again.`;
}

/** The grant an approval of a `custom-service` request writes. */
export function customServiceGrantAction(domain: string): FailedAction {
  return {
    ...APPROVE_REQUEST,
    generalSentence: `Imbue Studio couldn't save the permission for ${domain} just now. *Try approving again in a moment.*`,
    sentenceByCode: {
      ...APPROVE_REQUEST.sentenceByCode,
      UPSTREAM_UNREACHABLE: customServiceNotTakenSentence(domain),
      UPSTREAM_TIMEOUT: customServiceNotTakenSentence(domain),
    },
  };
}

/** Taking back the registration an approval of a `custom-service` request
 * made, once the approval was abandoned. Nothing can be tried again from
 * where it is said, so every way its machine was not asked reads the same,
 * by whichever path the machine is reached. */
export function removeRegistrationAction(domain: string): FailedAction {
  const notRemoved =
    `Imbue Studio couldn't remove the connection to ${domain} that approving this request set up. ` +
    "It stays on the workspace's machine with nothing signed in to it.";
  return {
    generalSentence: notRemoved,
    sentenceByCode: Object.fromEntries(
      ["UPSTREAM_UNREACHABLE", "UPSTREAM_TIMEOUT", ...MACHINE_NOT_ASKED_CODES].map((code) => [code, notRemoved]),
    ),
    noResponseSentence: notRemoved,
  };
}

/** The title of the notice for a registration a denial could not take back. */
export const REGISTRATION_NOT_REMOVED_TITLE = "Couldn't remove the connection";

/** What the credential form of a `custom-service` request says of typed
 * values the machine would not store, or that the service did not accept. */
export function customServiceCredentialsRejectedSentence(domain: string, code: string | null): string | null {
  if (code === "CREDENTIALS_REFUSED")
    return `Imbue Studio couldn't store those credentials for ${domain}. *Check them and approve again.*`;
  if (code === "CREDENTIALS_UNUSABLE")
    return credentialsUnusableSentence(domain, "Correct them if needed and approve again.");
  return null;
}

export type ResolutionWord = "granted" | "denied";

/** The notice an agent is sent for an answered request: the sentence, and
 * the tag its chat pairs the notice with the request's card by. The tag
 * carries the verdict, so the chat never has to recognise our phrasing. */
export function resolutionNotice(message: string, resolution: ResolutionWord, requestId: string): string {
  return `${message} (resolution: ${resolution}, request_id: ${requestId})`;
}

/** The badge the Permissions tab draws beside the switch of a permission
 * that is off and that "Allow once" answers still let `usesLeft` requests
 * through for. */
export function limitedGrantLabel(usesLeft: number): string {
  return usesLeft === 1 ? "Allowed once" : `Allowed ${String(usesLeft)} more times`;
}

/** What that badge says when it is pointed at: the switch beside it reads as
 * off, so this says why a request still goes through. */
export function limitedGrantNote(usesLeft: number): string {
  const requests = usesLeft === 1 ? "The next request that needs" : `The next ${String(usesLeft)} requests that need`;
  const goes = usesLeft === 1 ? "goes" : "go";
  return `${requests} this permission ${goes} through, although the switch is off. After that the agent has to ask again.`;
}

/** `useLimit` is the number of requests a grant holds for, or null for one that stands. */
export function predefinedGrantedMessage(
  displayName: string,
  grantedPermissions: readonly string[],
  account: string,
  useLimit: number | null = null,
): string {
  const accountClause = account === DEFAULT_ACCOUNT ? "" : ` for account '${account}'`;
  const granted =
    `Your permission request for ${displayName} was granted${accountClause} with the ` +
    `following permissions: ${grantedPermissions.join(", ")}.`;
  if (useLimit === null) return granted;
  const requestCount = useLimit === 1 ? "one request" : `${String(useLimit)} requests`;
  return (
    `${granted} The grant holds for ${requestCount} only: each request these permissions let through counts, ` +
    "whether or not the service then answers it, and so does a dry run. Ask again when you need more."
  );
}

/** The notice for a sentence the backend worded for the agent, which may end
 * with the request's tag already. */
export function resolutionNoticeFrom(message: string, resolution: ResolutionWord, requestId: string): string {
  const isTagged = message.trimEnd().endsWith(`request_id: ${requestId})`);
  return isTagged ? message : resolutionNotice(message, resolution, requestId);
}

/** What an agent is told of an answer when nothing worded the answer for it. */
export function requestAnsweredMessage(resolution: ResolutionWord): string {
  return `Your permission request was ${resolution}.`;
}

const FILE_SHARING_ACCESS_WORDS: Readonly<Record<string, string>> = { READ: "read-only ", WRITE: "read & write " };

/** What an agent is told when a request for a computer's own feature, or for
 * the Studio API, is denied on the machine that keeps it. `payload` is what
 * the agent asked for, named where the request names it. */
export function computerRequestDeniedMessage(kind: string, payload: Readonly<Record<string, unknown>>): string {
  switch (kind) {
    case "file-sharing": {
      const access = typeof payload.access === "string" ? (ownValue(FILE_SHARING_ACCESS_WORDS, payload.access) ?? "") : "";
      const path = typeof payload.path === "string" && payload.path !== "" ? ` for '${payload.path}'` : "";
      return `Your ${access}file-sharing permission request${path} was denied.`;
    }
    case "remote-execution": {
      const what = typeof payload.program === "string" && payload.program !== "" ? `run ${payload.program}` : "run commands";
      return `Your request to ${what} on the user's computer was denied. Do not ask again unless the user raises it.`;
    }
    case "workspace":
      return "Your cross-workspace permission request was denied.";
    case "accounts":
      return "Your request to list this device's signed-in accounts was denied.";
    default:
      return requestAnsweredMessage("denied");
  }
}

export function predefinedDeniedMessage(displayName: string): string {
  return `Your permission request for ${displayName} was denied.`;
}

/** The denial of a request whose dialog offered nothing but Deny, so the
 * agent is told why and does not ask again for what no one can set up. */
export function predefinedDeniedCannotSetUpMessage(displayName: string): string {
  return (
    `Your permission request for ${displayName} was denied: ${displayName} has no browser ` +
    "sign-in, and Imbue Studio can't tell which credentials it needs, so the user cannot set it up from the " +
    "permission dialog."
  );
}

/** How the denial of a request ends when it could only be approved with a
 * browser sign-in the client has none for. */
const NEEDS_BROWSER_SIGN_IN_ELSEWHERE =
  "needs a browser sign-in, which the client the user answered from does not have. The user can approve it from " +
  `${ON_A_COMPUTER}, so ask again only if they say they are at one.`;

/** The denial of a request whose service could only be connected with a
 * browser sign-in, from a client that has no browser to sign in with. The
 * agent is told the request can succeed elsewhere, so it may ask again once
 * the user says they are at a computer. */
export function predefinedDeniedNeedsBrowserSignInMessage(displayName: string): string {
  return (
    `Your permission request for ${displayName} was denied: connecting ${displayName} ` +
    NEEDS_BROWSER_SIGN_IN_ELSEWHERE
  );
}

export function customServiceDeniedNeedsBrowserSignInMessage(baseApiUrl: string): string {
  return (
    `Your request to store credentials for ${baseApiUrl} was denied: connecting it ` + NEEDS_BROWSER_SIGN_IN_ELSEWHERE
  );
}

export function customServiceGrantedMessage(baseApiUrl: string): string {
  return (
    `Your request to store credentials for ${baseApiUrl} was granted. They are stored securely and ` +
    `this workspace can use them; requests to ${baseApiUrl} will have them attached.`
  );
}

export function customServiceDeniedMessage(baseApiUrl: string): string {
  return `Your request to store credentials for ${baseApiUrl} was denied.`;
}

export function customServiceDeniedCannotSetUpMessage(baseApiUrl: string): string {
  return (
    `Your request to store credentials for ${baseApiUrl} was denied: it has no browser sign-in, and Imbue ` +
    "Studio can't tell which credentials it needs, so the user cannot set it up from the permission dialog."
  );
}

/** The denial of a request whose sign-in the server it names does not vouch
 * for. Nothing the user can do makes it right: the agent has to ask again,
 * so it is told what the server publishes. */
export function customServiceRefusedSignInMessage(baseApiUrl: string, reason: string): string {
  return (
    `Your request to store credentials for ${baseApiUrl} was denied because its sign-in could not be ` +
    `trusted: ${reason} Nothing was stored. You can ask again with a corrected sign-in.`
  );
}

/** Why a sign-in was refused, from the endpoints the server publishes.
 * `detail` is the machine's own account of why the endpoints of a server that
 * publishes none could not stay with the request's domain. */
export function loginMismatchReason(
  mcpEndpoint: string,
  domain: string,
  published: readonly PublishedAuthorizationServer[],
  detail: string,
): string {
  if (published.length === 0)
    return (
      `${mcpEndpoint} publishes no OAuth metadata to check the sign-in against, so its ` +
      `endpoints have to stay with ${domain}: ${detail}`
    );
  const lines = published.map(
    (server) =>
      `${server.issuer}: authorization endpoint ${server.authorization_endpoint}, ` +
      `token endpoint ${server.token_endpoint}, ` +
      `registration endpoint ${server.registration_endpoint ?? "none published"}`,
  );
  return `${mcpEndpoint} publishes different OAuth endpoints than the request names. Published:\n${lines.join("\n")}`;
}
