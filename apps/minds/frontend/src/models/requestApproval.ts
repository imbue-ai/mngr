// What approving a request for a third-party service does: a sequence of the
// owner's operations. Register the service (a `custom-service` request),
// establish the account's credentials when it has none that work, write the
// grant, set the route when a proxy was asked for and left on, and record the
// verdict with the notice for the agent.
//
// A machine that keeps its requests takes the grant and the verdict in one
// change (`requests.resolveKept`), which also puts this computer first on
// the service's route once this computer has agreed to send the service's
// requests out. It tells no agent, so the notice is then sent from here.
//
// A step that fails leaves the request pending with the reason. Approving
// again starts from the step that failed: `ApprovalProgress` keeps what the
// earlier steps came to, and each of them is one that does no harm twice.

import { DEFAULT_ACCOUNT } from "../machine/accounts";
import { WILDCARD_PERMISSION_NAME, findScope, findService, storedAccountsOf } from "../machine/catalogReading";
import {
  blankCredentialLabels,
  typedCredentialValues,
  typedCredentialsAccount,
  unusableCredentialFormMessage,
} from "../machine/credentialsForm";
import {
  baseApiUrlForDomain,
  customServiceConnect,
  customServiceCredentialsPrompt,
  customServiceName,
  existingCustomService,
  readCustomServicePayload,
} from "../machine/customServiceDialog";
import type { CustomServiceRequestPayload } from "../machine/customServiceDialog";
import { readPredefinedPayload } from "../machine/predefinedDialog";
import { decideProxy, proxyNoteFor } from "../machine/requestedProxy";
import type { ProxyDecision } from "../machine/requestedProxy";
import type { ThisComputer } from "../machine/thisComputer";
import type {
  CustomServicePermissionDetail,
  ManualCredentialsPrompt,
  PredefinedPermissionDetail,
} from "../machine/views";
import {
  PROXY_NO_LONGER_SUPPORTED_SENTENCE,
  RESOLVE_REQUEST,
  accountNameMissingSentence,
  approvalGrantAction,
  approvalRouteAction,
  approvalSignInAction,
  connectionSetupAction,
  customServiceCredentialsRejectedSentence,
  customServiceGrantAction,
  customServiceGrantedMessage,
  customServiceRefusedSignInMessage,
  customServiceSignInAction,
  grantWithVerdictAction,
  incompleteCredentialsSentence,
  latchkeyDetailOf,
  loginMismatchReason,
  machineFailure,
  predefinedGrantedMessage,
  removeRegistrationAction,
  resolutionNotice,
  signedInAsAnotherAccountSentence,
  typedCredentialsRejectedSentence,
} from "../machine/wording";
import type { FailedAction, MachineFailure, ResolutionWord } from "../machine/wording";
import { askComputer } from "../platform/adapter";
import type { PlatformAdapter } from "../platform/adapter";
import type {
  MachineCatalog,
  MachineSnapshot,
  PermissionRequest,
  PolicyGrantBody,
  PublishedAuthorizationServer,
  RequestVerdictWord,
  SignInMethod,
} from "../platform/machine/operations";
import { refusalCodeOf } from "../platform/machine/sender";
import type { ClientResult, RequestResult } from "../platform/result";
import { readCatalog } from "./machineState";
import type { MachineState } from "./machineState";
import { tellAgent } from "./requestNotice";
import type { AgentTold } from "./requestNotice";

export type ApprovalOutcome =
  /** The verdict is recorded. `telling` resolves to whether the agent was
   * told: the notice may still be on its way to its chat. */
  | { kind: "GRANTED"; telling: Promise<AgentTold> }
  /** The request was denied in place of approved: nothing the user could do
   * would have made it right. */
  | { kind: "DENIED"; telling: Promise<AgentTold> }
  /** Another client gave the request its verdict first. `isAccountConnected`
   * says this approval had put an account's credentials in place by then,
   * which stay whatever the verdict. */
  | { kind: "ALREADY_RESOLVED"; verdict: RequestVerdictWord; isAccountConnected: boolean }
  /** The user ended the sign-in. Nothing went wrong, and the request waits. */
  | { kind: "CANCELLED" }
  /** The credential form has to be filled in, or filled in again. */
  | { kind: "NEEDS_CREDENTIALS"; prompt: ManualCredentialsPrompt; isRejection: boolean; details: string }
  /** The sign-in for the account the agent asked for stored `account`
   * instead, which stays stored but is not granted. */
  | { kind: "SIGNED_IN_AS_ANOTHER_ACCOUNT"; account: string; message: string }
  /** A step failed. `isRequestGone` says the request has a verdict all the
   * same. `unconfirmed` is the verdict the failed step sent the machine that
   * keeps the request, or null when it sent none. */
  | { kind: "FAILED"; failure: MachineFailure; isRequestGone: boolean; unconfirmed: UnconfirmedVerdict | null };

/** A verdict sent to the machine that keeps a request, whose answer did not
 * say what became of it: the machine may have recorded it all the same, and
 * the agent is then owed `notice`. */
export interface UnconfirmedVerdict {
  verdict: RequestVerdictWord;
  notice: string;
}

/** What the steps of an approval came to so far, kept between attempts. */
export interface ApprovalProgress {
  /** The machine as the last step that changed it left it. */
  state: MachineState;
  /** The account choice the account below was established for. */
  accountChoice: string | null;
  /** The account the grant is for, once a step of this approval put its
   * credentials in place. A stored account taken as it is is not kept here:
   * whether it needs a credential step is decided again on each attempt, from
   * what the check of the dialog's accounts has said by then. */
  account: string | null;
  // CLEANUP: delete `grantKey`, `proxy` and `isProxyOnWhenDecided` with `settleProxy` and the steps of
  // `grantAndResolve` that keep them, in phase 14 of specs/web-desktop-consolidation/spec.md.
  /** What was granted, as a key of the account and the permissions; null before the grant. */
  grantKey: string | null;
  /** What became of the proxy the agent asked for; null before the route step. */
  proxy: ProxyDecision | null;
  /** Whether the proxy switch was on when `proxy` was decided. */
  isProxyOnWhenDecided: boolean;
  /** Whether this approval registered the service, as opposed to finding it registered. */
  didRegisterService: boolean;
  /** Whether a step of this approval stored an account's credentials, which
   * stay whatever becomes of the request. */
  didConnectAccount: boolean;
}

export function newApprovalProgress(state: MachineState): ApprovalProgress {
  return {
    state,
    accountChoice: null,
    account: null,
    grantKey: null,
    proxy: null,
    isProxyOnWhenDecided: false,
    didRegisterService: false,
    didConnectAccount: false,
  };
}

/** What the credential form of a dialog carries. */
export interface TypedCredentials {
  valueByParameterName: Readonly<Record<string, string>>;
  accountName: string;
}

export interface ApprovalContext {
  platform: PlatformAdapter;
  workspaceId: string;
  request: PermissionRequest;
  /** Whether the workspace's machine keeps the request, and so records the
   * grant and the verdict in one change. */
  isKeptOnMachine: boolean;
  thisComputer: ThisComputer;
  progress: ApprovalProgress;
  /** Whether the dialog's proxy switch is on; read only when the dialog drew it. */
  isProxyOn: boolean;
  /** The number of requests the grant holds for, or null for a grant that
   * stands. Only a machine that keeps the request, and whose doorway names
   * `requests.grant-limited`, takes a limit. */
  useLimit: number | null;
  /** The open credential form's values, or null when no form is up. */
  typed: TypedCredentials | null;
  /** The method a browser sign-in of a predefined service goes by in place
   * of the service's own, or null for its own. */
  signInMethod: SignInMethod | null;
  /** Called around a browser sign-in, so the page can offer Cancel while it runs. */
  onSignInRunning: (isRunning: boolean) => void;
}

const SIGN_IN_CANCELLED_CODE = "SIGN_IN_CANCELLED";
const UNKNOWN_REQUEST_CODE = "UNKNOWN_REQUEST";
const REQUEST_RESOLVED_CODE = "REQUEST_RESOLVED";

/** A request that was refused or went unanswered. */
type Refusal = Extract<RequestResult, { ok: false }>;

function failed(
  context: ApprovalContext,
  action: FailedAction,
  result: Refusal,
  isRequestGone = false,
  unconfirmed: UnconfirmedVerdict | null = null,
): ApprovalOutcome {
  return {
    kind: "FAILED",
    failure: machineFailure(action, result, context.platform.workspace.routes.gettingCurrent),
    isRequestGone,
    unconfirmed,
  };
}

/** Typed values the machine would not store, or that did not work, as the
 * form shows them: its instruction replaced by what went wrong. */
function credentialsRejected(prompt: ManualCredentialsPrompt, message: string, result: Refusal): ApprovalOutcome {
  return {
    kind: "NEEDS_CREDENTIALS",
    prompt: { ...prompt, message },
    isRejection: true,
    details: latchkeyDetailOf(result),
  };
}

/** Run a browser sign-in, and read the machine again when the sign-in's
 * answer carries no snapshot. A sign-in stands whether or not that read
 * answers: its account comes with no snapshot then, and the step after it
 * answers the machine as it left it. */
async function signIn(
  context: ApprovalContext,
  service: string,
  account: string | null,
  isNewAccount: boolean,
  method: SignInMethod | null,
): Promise<ClientResult<{ account: string; snapshot: MachineSnapshot | null }>> {
  context.onSignInRunning(true);
  const result = await context.platform.machine.credentials
    .signIn(context.workspaceId, { service, account, is_new_account: isNewAccount, method })
    .finally(() => context.onSignInRunning(false));
  if (!result.ok || result.body.snapshot !== null) return result;
  const snapshot = await context.platform.machine.state.snapshot(context.workspaceId);
  return {
    ok: true,
    status: result.status,
    body: { account: result.body.account, snapshot: snapshot.ok ? snapshot.body : null },
  };
}

/** Hold the machine as a sign-in left it, when the sign-in could say. */
function adoptSignInSnapshot(progress: ApprovalProgress, snapshot: MachineSnapshot | null): void {
  if (snapshot !== null) progress.state = { ...progress.state, snapshot };
}

// CLEANUP: delete `settleProxy` in phase 14 of specs/web-desktop-consolidation/spec.md, once every machine
// keeps its own requests and so takes the route with the grant and the verdict (`requests.resolveKept`).
/** Put this computer first on the service's route when the agent asked for a
 * proxy and the user left it on, and say what became of the ask. */
async function settleProxy(
  context: ApprovalContext,
  isProxyRequested: boolean,
  isSwitchDrawn: boolean,
  serviceName: string,
  routeAction: FailedAction,
): Promise<ApprovalOutcome | ProxyDecision> {
  const { progress } = context;
  // A decision that wrote the route stands; one that wrote nothing is made
  // again when the user has moved the switch since.
  const isRouteWritten = progress.proxy?.kind === "PUT_FIRST" && progress.proxy.route !== null;
  if (progress.proxy !== null && (isRouteWritten || progress.isProxyOnWhenDecided === context.isProxyOn))
    return progress.proxy;
  const decision = decideProxy(
    isProxyRequested,
    isSwitchDrawn,
    context.isProxyOn,
    serviceName,
    progress.state.snapshot,
    context.thisComputer,
    context.platform.capabilities.hasComputer,
  );
  if (decision.kind === "NO_LONGER_SUPPORTED") return proxyNoLongerSupported(decision.reason);
  if (decision.kind === "PUT_FIRST" && decision.route !== null) {
    const routed = await context.platform.machine.policy.route(context.workspaceId, {
      service: serviceName,
      route: decision.route,
    });
    if (!routed.ok) return failed(context, routeAction, routed);
    if (routed.body.snapshot !== null) progress.state = { ...progress.state, snapshot: routed.body.snapshot };
  }
  progress.proxy = decision;
  progress.isProxyOnWhenDecided = context.isProxyOn;
  return decision;
}

function isOutcome(value: ApprovalOutcome | ProxyDecision): value is ApprovalOutcome {
  return value.kind === "FAILED";
}

function proxyNoLongerSupported(reason: string): ApprovalOutcome {
  return {
    kind: "FAILED",
    failure: {
      error: { message: PROXY_NO_LONGER_SUPPORTED_SENTENCE, details: reason },
      remedy: null,
      isReportable: false,
      code: null,
    },
    isRequestGone: false,
    unconfirmed: null,
  };
}

const RESOLUTION_BY_VERDICT: Readonly<Record<RequestVerdictWord, ResolutionWord>> = {
  GRANTED: "granted",
  DENIED: "denied",
};

/** The verdict a `REQUEST_RESOLVED` refusal says the request already has, or
 * null when it names none this build knows. */
export function verdictAlreadyGiven(result: RequestResult): RequestVerdictWord | null {
  if (result.ok || refusalCodeOf(result) !== REQUEST_RESOLVED_CODE || result.body === null) return null;
  const verdict = (result.body as { verdict?: unknown }).verdict;
  return verdict === "GRANTED" || verdict === "DENIED" ? verdict : null;
}

/** How a refused verdict ends an approval. A request that has a verdict
 * already is gone, whichever verdict it has. `sent` is the verdict as the
 * machine that keeps the request was sent it, which any other refusal leaves
 * unconfirmed. */
function verdictRefused(
  context: ApprovalContext,
  action: FailedAction,
  result: Refusal,
  sent: UnconfirmedVerdict | null = null,
): ApprovalOutcome {
  const given = verdictAlreadyGiven(result);
  if (given !== null)
    return { kind: "ALREADY_RESOLVED", verdict: given, isAccountConnected: context.progress.didConnectAccount };
  const code = refusalCodeOf(result);
  const isRequestGone = code === UNKNOWN_REQUEST_CODE || code === REQUEST_RESOLVED_CODE;
  return failed(context, action, result, isRequestGone, isRequestGone ? null : sent);
}

/** Record a verdict with what the agent is told of it. A machine that keeps
 * its requests records the verdict, with `grant` when it is given, and the
 * notice is then sent from here. Any other machine's verdict is recorded by
 * the backend, which sends the notice it is handed. */
async function recordVerdict(
  context: ApprovalContext,
  verdict: RequestVerdictWord,
  message: string,
  onMachine: { grant?: PolicyGrantBody; action: FailedAction } = { action: RESOLVE_REQUEST },
): Promise<ApprovalOutcome> {
  const { platform, workspaceId, request } = context;
  const resolution = RESOLUTION_BY_VERDICT[verdict];
  const notice = resolutionNotice(message, resolution, request.request_id);
  // CLEANUP: delete this branch with the backend's requests/<id>/resolve route, in phase 14 of
  // specs/web-desktop-consolidation/spec.md, once every machine keeps and answers its own requests.
  if (!context.isKeptOnMachine) {
    const resolved = await platform.machine.requests.resolve(workspaceId, request.request_id, { verdict, notice });
    if (!resolved.ok) return verdictRefused(context, RESOLVE_REQUEST, resolved);
    return { kind: verdict, telling: Promise.resolve("TOLD") };
  }
  const resolved =
    onMachine.grant !== undefined && context.useLimit !== null
      ? await platform.machine.requests.grantKeptLimited(workspaceId, {
          request_id: request.request_id,
          grant: onMachine.grant,
          use_limit: context.useLimit,
        })
      : await platform.machine.requests.resolveKept(workspaceId, {
          request_id: request.request_id,
          verdict,
          ...(onMachine.grant === undefined ? {} : { grant: onMachine.grant }),
        });
  if (!resolved.ok) return verdictRefused(context, onMachine.action, resolved, { verdict, notice });
  context.progress.state = { ...context.progress.state, snapshot: resolved.body.snapshot };
  return { kind: verdict, telling: tellAgent(platform, request, notice, resolution) };
}

/** What granting a request writes, and how its steps are worded. */
interface GrantedRequest {
  grant: PolicyGrantBody;
  serviceName: string;
  isProxyRequested: boolean;
  isSwitchDrawn: boolean;
  grantAction: FailedAction;
  routeAction: FailedAction;
  /** The sentence the agent is told, given what became of the proxy it asked for. */
  messageFor: (proxy: ProxyDecision) => string;
}

/** Write the grant, set the route for a proxy that was asked for and left
 * on, and record the verdict. */
async function grantAndResolve(context: ApprovalContext, granted: GrantedRequest): Promise<ApprovalOutcome> {
  const { platform, workspaceId, progress } = context;
  const { grant, serviceName } = granted;
  // CLEANUP: delete this branch (the grant, the route and the verdict as three steps) with the backend's
  // requests/<id>/resolve route, in phase 14 of specs/web-desktop-consolidation/spec.md, once every machine keeps and
  // answers its own requests.
  if (!context.isKeptOnMachine) {
    if (context.useLimit !== null)
      throw new Error("Only a machine that keeps its requests grants one for a number of requests.");
    const grantKey = JSON.stringify([grant.account, grant.permissions]);
    if (progress.grantKey !== grantKey) {
      const written = await platform.machine.policy.grant(workspaceId, grant);
      if (!written.ok) return failed(context, granted.grantAction, written);
      progress.state = { ...progress.state, snapshot: written.body.snapshot };
      progress.grantKey = grantKey;
    }
    const proxy = await settleProxy(
      context,
      granted.isProxyRequested,
      granted.isSwitchDrawn,
      serviceName,
      granted.routeAction,
    );
    if (isOutcome(proxy)) return proxy;
    return recordVerdict(context, "GRANTED", granted.messageFor(proxy));
  }
  const proxy = decideProxy(
    granted.isProxyRequested,
    granted.isSwitchDrawn,
    context.isProxyOn,
    serviceName,
    progress.state.snapshot,
    context.thisComputer,
    platform.capabilities.hasComputer,
  );
  if (proxy.kind === "NO_LONGER_SUPPORTED") return proxyNoLongerSupported(proxy.reason);
  const isPutFirst = proxy.kind === "PUT_FIRST" && proxy.route !== null;
  if (isPutFirst) {
    // The machine sends a service's requests only to a computer that agreed
    // to send them out, so this computer agrees before the route names it.
    const agreed = await askComputer(platform, "hasComputer", (computer) =>
      computer.deviceGrants.setRouteAgreement(workspaceId, { service: serviceName, is_agreed: true }),
    );
    if (!agreed.ok) return failed(context, granted.routeAction, agreed);
  }
  return recordVerdict(context, "GRANTED", granted.messageFor(proxy), {
    grant: isPutFirst ? { ...grant, proxy_device_id: context.thisComputer.deviceId } : grant,
    action: grantWithVerdictAction(granted.grantAction),
  });
}

/** Establish the credentials of the account a `predefined` approval grants,
 * and answer the account with whether a credential step ran for it; or how
 * the approval ended instead. */
async function establishPredefinedAccount(
  context: ApprovalContext,
  detail: PredefinedPermissionDetail,
  selectedAccount: string,
): Promise<ApprovalOutcome | { account: string; isCredentialStepRun: boolean }> {
  const { workspaceId, progress } = context;
  const machine = context.platform.machine;
  const stored = storedAccountsOf(progress.state.snapshot, detail.service_name);
  // A value that names a stored account always is that account; only a value
  // that matches none (the new-account choice, an account the agent asked
  // for that is not connected) adds one.
  const chosen = stored.includes(selectedAccount) ? selectedAccount : null;
  const isSetupNeeded =
    detail.account_choices.find((choice) => choice.value === selectedAccount)?.is_credential_setup_needed ?? true;
  if (chosen !== null && !isSetupNeeded) return { account: chosen, isCredentialStepRun: false };

  if (!detail.is_browser_auth_supported || context.typed !== null) {
    const prompt = detail.manual_credentials;
    // Nothing to ask for: the dialog shows the reason and offers no Approve.
    if (prompt === null || prompt.parameters.length === 0)
      return {
        kind: "NEEDS_CREDENTIALS",
        prompt: prompt ?? { parameters: [], message: "" },
        isRejection: false,
        details: "",
      };
    if (context.typed === null) return { kind: "NEEDS_CREDENTIALS", prompt, isRejection: false, details: "" };
    // A new account can only be named by the user when the service already
    // has one: its first is the unnamed default.
    const isAccountNameRequired = selectedAccount === detail.new_account_value && stored.length > 0;
    const account = typedCredentialsAccount(
      selectedAccount,
      context.typed.accountName,
      isAccountNameRequired,
      detail.new_account_value,
    );
    const reshow = (message: string): ApprovalOutcome => ({
      kind: "NEEDS_CREDENTIALS",
      prompt: { ...prompt, message },
      isRejection: true,
      details: "",
    });
    if (isAccountNameRequired && account === "") return reshow(accountNameMissingSentence(detail.display_name));
    const blank = blankCredentialLabels(prompt.parameters, context.typed.valueByParameterName);
    if (blank.length > 0) return reshow(incompleteCredentialsSentence(detail.display_name, blank));
    const added = await machine.credentials.add(workspaceId, {
      service: detail.service_name,
      account,
      values: typedCredentialValues(prompt.parameters, context.typed.valueByParameterName),
    });
    if (!added.ok) {
      const rejection = typedCredentialsRejectedSentence(detail.display_name, refusalCodeOf(added));
      return rejection === null
        ? failed(context, approvalGrantAction(detail.display_name), added)
        : credentialsRejected(prompt, rejection, added);
    }
    progress.state = { ...progress.state, snapshot: added.body.snapshot };
    progress.didConnectAccount = true;
    return { account, isCredentialStepRun: true };
  }

  // The first sign-in to a service, and a stored account's sign-in again, run
  // where the user is already logged in. Another account of a connected
  // service is signed in to where a different one can be picked: an empty
  // browser, or the user's own where the service asks which account to use.
  const signedIn = await signIn(
    context,
    detail.service_name,
    chosen,
    chosen === null && stored.length > 0,
    context.signInMethod,
  );
  if (!signedIn.ok) {
    if (refusalCodeOf(signedIn) === SIGN_IN_CANCELLED_CODE) return { kind: "CANCELLED" };
    return failed(context, approvalSignInAction(detail.display_name, latchkeyDetailOf(signedIn)), signedIn);
  }
  adoptSignInSnapshot(progress, signedIn.body.snapshot);
  progress.didConnectAccount = true;
  // A sign-in that names no account stores whichever one the user signs in
  // as, which can be another than the one the agent asked for and will go on using.
  const isRequestedAccount = chosen === null && selectedAccount !== detail.new_account_value;
  if (isRequestedAccount && signedIn.body.account !== selectedAccount)
    return {
      kind: "SIGNED_IN_AS_ANOTHER_ACCOUNT",
      account: signedIn.body.account,
      message: signedInAsAnotherAccountSentence(detail.display_name, signedIn.body.account, selectedAccount),
    };
  return { account: signedIn.body.account, isCredentialStepRun: true };
}

export async function approvePredefinedRequest(
  context: ApprovalContext,
  detail: PredefinedPermissionDetail,
  selectedAccount: string,
  permissions: readonly string[],
): Promise<ApprovalOutcome> {
  const { progress } = context;
  const payload = readPredefinedPayload(context.request);
  const found = findScope(progress.state.catalog, detail.scope);
  const serviceLabel = found?.service.display_name ?? detail.display_name;

  const kept = progress.accountChoice === selectedAccount ? progress.account : null;
  let account: string;
  if (kept !== null) {
    account = kept;
  } else {
    const established = await establishPredefinedAccount(context, detail, selectedAccount);
    if ("kind" in established) return established;
    account = established.account;
    // Only an account a credential step ran for is kept between attempts.
    progress.account = established.isCredentialStepRun ? account : null;
    progress.accountChoice = established.isCredentialStepRun ? selectedAccount : null;
    if (established.isCredentialStepRun) progress.grantKey = null;
  }

  return grantAndResolve(context, {
    grant: { scope: detail.scope, account, permissions },
    serviceName: detail.service_name,
    isProxyRequested: payload.isProxyRequested,
    isSwitchDrawn: detail.proxy !== null,
    grantAction: approvalGrantAction(detail.display_name),
    routeAction: approvalRouteAction(detail.display_name),
    messageFor: (proxy) =>
      predefinedGrantedMessage(detail.display_name, permissions, account, context.useLimit) +
      proxyNoteFor(proxy, serviceLabel),
  });
}

function publishedOf(result: Refusal): PublishedAuthorizationServer[] {
  const published = result.body === null ? null : (result.body as { published?: unknown }).published;
  if (!Array.isArray(published)) return [];
  return published.filter(
    (server): server is PublishedAuthorizationServer =>
      server !== null &&
      typeof server === "object" &&
      typeof (server as PublishedAuthorizationServer).issuer === "string" &&
      typeof (server as PublishedAuthorizationServer).authorization_endpoint === "string" &&
      typeof (server as PublishedAuthorizationServer).token_endpoint === "string",
  );
}

/** `catalog` as it reads once the service `serviceName` has left the machine. */
function withoutService(catalog: MachineCatalog, serviceName: string): MachineCatalog {
  return { ...catalog, services: catalog.services.filter((service) => service.name !== serviceName) };
}

/** What approving comes to for a service that takes a browser sign-in this
 * client cannot run: the dialog says it cannot be set up from here, and
 * offers no Approve. */
function browserSignInNeeded(payload: CustomServiceRequestPayload): ApprovalOutcome {
  return {
    kind: "NEEDS_CREDENTIALS",
    prompt: { parameters: [], message: unusableCredentialFormMessage(payload.domain) },
    isRejection: false,
    details: "",
  };
}

export async function approveCustomServiceRequest(
  context: ApprovalContext,
  detail: CustomServicePermissionDetail,
): Promise<ApprovalOutcome> {
  const { workspaceId, progress, request } = context;
  const machine = context.platform.machine;
  const payload = readCustomServicePayload(request);
  const serviceName = customServiceName(payload.domain, payload.scheme);
  const baseApiUrl = baseApiUrlForDomain(payload.domain, payload.scheme);
  const hasBrowserSignIn = context.platform.capabilities.hasServiceSignIn;
  // A service that takes a browser sign-in this client cannot run is not
  // registered for a connection nothing here could finish.
  if (
    customServiceConnect(existingCustomService(progress.state.catalog, payload), payload, hasBrowserSignIn) ===
    "NEEDS_BROWSER_SIGN_IN"
  )
    return browserSignInNeeded(payload);

  // The service has to be registered first: a machine cannot sign in to a
  // service it has not been told about. One it already has is kept as it is.
  if (existingCustomService(progress.state.catalog, payload) === null) {
    const registered = await machine.services.register(workspaceId, {
      domain: payload.domain,
      scheme: payload.scheme,
      ...(payload.login === null ? {} : { login: payload.login }),
      ...(payload.header === null ? {} : { header: payload.header }),
    });
    if (!registered.ok && refusalCodeOf(registered) === "LOGIN_MISMATCH") {
      // The server the request names does not vouch for its sign-in, and
      // nothing the user can do makes that right: the agent has to ask again,
      // so it is told what the server publishes.
      const mcpEndpoint = payload.login?.flow_params.mcpEndpoint;
      const reason = loginMismatchReason(
        typeof mcpEndpoint === "string" ? mcpEndpoint : baseApiUrl,
        payload.domain,
        publishedOf(registered),
        latchkeyDetailOf(registered),
      );
      return recordVerdict(context, "DENIED", customServiceRefusedSignInMessage(baseApiUrl, reason));
    }
    let latest: MachineSnapshot;
    if (registered.ok) {
      latest = registered.body.snapshot;
    } else if (refusalCodeOf(registered) === "SERVICE_EXISTS") {
      // The machine has the service, described another way than the request
      // describes it: it is kept as it is, and read as the machine has it.
      const reread = await machine.state.snapshot(workspaceId);
      if (!reread.ok) return failed(context, connectionSetupAction(payload.domain), reread);
      latest = reread.body;
    } else {
      return failed(context, connectionSetupAction(payload.domain), registered);
    }
    // Kept from here on, whatever the read below comes to: a denial takes
    // back a registration this approval made.
    if (registered.ok) progress.didRegisterService = true;
    const catalog = await readCatalog(machine, workspaceId, latest.catalog_version);
    if (!catalog.ok) return failed(context, connectionSetupAction(payload.domain), catalog);
    progress.state = { snapshot: latest, catalog: catalog.body };
  }
  const service = findService(progress.state.catalog, serviceName);
  if (service === null)
    return {
      kind: "FAILED",
      failure: {
        error: {
          message: connectionSetupAction(payload.domain).generalSentence,
          details: `The machine's catalog does not list ${serviceName}.`,
        },
        remedy: null,
        isReportable: true,
        code: null,
      },
      isRequestGone: false,
      unconfirmed: null,
    };

  if (progress.account === null) {
    const connect = customServiceConnect(
      existingCustomService(progress.state.catalog, payload),
      payload,
      hasBrowserSignIn,
    );
    // The machine had the service already, as the catalog read again shows
    // it: with a sign-in the request did not name.
    if (connect === "NEEDS_BROWSER_SIGN_IN") return browserSignInNeeded(payload);
    if (connect === "BROWSER_SIGN_IN") {
      const signedIn = await signIn(context, serviceName, null, false, null);
      if (!signedIn.ok) {
        if (refusalCodeOf(signedIn) !== SIGN_IN_CANCELLED_CODE)
          return failed(context, customServiceSignInAction(payload.domain), signedIn);
        // A registration this approval made, whose sign-in was then
        // abandoned, is taken back: nothing is connected to it.
        if (progress.didRegisterService) {
          const removed = await machine.services.remove(workspaceId, { service: serviceName });
          if (!removed.ok) return failed(context, removeRegistrationAction(payload.domain), removed);
          const catalog = await readCatalog(machine, workspaceId, removed.body.snapshot.catalog_version);
          // The service is gone whether or not the catalog could be read
          // again, so the next Approve has to find it missing.
          progress.state = {
            snapshot: removed.body.snapshot,
            catalog: catalog.ok ? catalog.body : withoutService(progress.state.catalog, serviceName),
          };
          progress.didRegisterService = false;
        }
        return { kind: "CANCELLED" };
      }
      adoptSignInSnapshot(progress, signedIn.body.snapshot);
      progress.account = signedIn.body.account;
      progress.didConnectAccount = true;
    } else {
      // No browser sign-in this client can run, so the credentials are
      // typed. They can only be asked for once the service is registered,
      // which is what gives it fields: the first Approve lands here with
      // nothing filled in.
      const prompt = customServiceCredentialsPrompt(service, payload);
      const isFilledIn =
        context.typed !== null && blankCredentialLabels(prompt.parameters, context.typed.valueByParameterName).length === 0;
      if (prompt.parameters.length === 0 || context.typed === null || !isFilledIn)
        return { kind: "NEEDS_CREDENTIALS", prompt, isRejection: false, details: "" };
      const added = await machine.credentials.add(workspaceId, {
        service: serviceName,
        account: DEFAULT_ACCOUNT,
        values: typedCredentialValues(prompt.parameters, context.typed.valueByParameterName),
      });
      if (!added.ok) {
        const rejection = customServiceCredentialsRejectedSentence(payload.domain, refusalCodeOf(added));
        return rejection === null
          ? failed(context, connectionSetupAction(payload.domain), added)
          : credentialsRejected(prompt, rejection, added);
      }
      progress.state = { ...progress.state, snapshot: added.body.snapshot };
      progress.account = DEFAULT_ACCOUNT;
      progress.didConnectAccount = true;
    }
  }
  const account = progress.account;

  // The scope is pinned to one origin, and a registered service has no
  // permissions to choose between.
  return grantAndResolve(context, {
    grant: { scope: serviceName, account, permissions: [WILDCARD_PERMISSION_NAME] },
    serviceName,
    isProxyRequested: payload.isProxyRequested,
    isSwitchDrawn: detail.proxy !== null,
    grantAction: customServiceGrantAction(payload.domain),
    routeAction: approvalRouteAction(payload.domain),
    messageFor: (proxy) => customServiceGrantedMessage(baseApiUrl) + proxyNoteFor(proxy, baseApiUrl),
  });
}
