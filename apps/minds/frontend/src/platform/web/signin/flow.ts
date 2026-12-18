// A browser sign-in from a tab, which has no browser latchkey could drive:
// the connector lends a sandbox that runs one, the page shows it in a frame,
// and the tab carries the account the sign-in stored from the sandbox to the
// workspace's machine
// (specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md, sections
// 4.1 and 4.9).
//
// One sign-in runs at a time, and at most one sandbox is held: the one a
// sign-in runs in, or one made ready for a sign-in that is likely to follow.
// Nothing of the owner's reaches a sandbox before the sign-in is asked for.
// Until then it holds the key and no browser state, and the state the
// machine handed out waits here, encrypted.
//
// Every step is a request that may be sent again, and the sign-in is followed
// by asking the sandbox how it stands. No step waits on one request that has
// to outlive a tab the browser has suspended.
//
// A sign-in that is a plain OAuth redirect shows no browser of the sandbox's:
// its login page opens in a new tab of the browser the owner runs this tab
// in, and the sandbox only exchanges the code that tab comes back with
// (specs/web-own-browser-sign-in/spec.md, sections 4.1 and 4.8). The browser
// the machine handed out is never sent to the sandbox for such a sign-in, and
// none is taken back.

import type {
  AuthSandbox,
  AuthSandboxMint,
  ConnectorAuthSandboxes,
} from "../../connector/authSandboxes";
import {
  AUTH_SANDBOX_DESTROYED,
  AUTH_SANDBOX_LIMIT_CODE,
  AUTH_SANDBOX_MINT_IN_PROGRESS_CODE,
} from "../../connector/authSandboxes";
import { connectorFailureOf } from "../../connector/failure";
import type { MachineBrowserState } from "../../machine/browserState";
import type { MachineCredentials } from "../../machine/credentials";
import type { MachineDoorway } from "../../machine/doorway";
import { BROWSER_STATE_TAKE_BACK_LIMIT_BYTES } from "../../machine/operations";
import type {
  BrowserStateExportAnswer,
  CatalogRegistration,
  CatalogService,
  CredentialsSignInAnswer,
  CredentialsSignInBody,
  MachineCatalog,
  MachineSnapshot,
} from "../../machine/operations";
import { ownValue } from "../../../machine/ownValue";
import { SIGN_IN_BROWSERS, signInBrowserFor } from "../../../machine/signInBrowser";
import type { SignInBrowser } from "../../../machine/signInBrowser";
import { refusalCodeOf } from "../../machine/sender";
import type {
  SignInPhase,
  SignInRemember,
  SignInSession,
} from "../../machine/signInSession";
import type { MachineState } from "../../machine/state";
import type { ClientResult, RequestResult } from "../../result";
import { readWebChannel } from "../channel";
import {
  cancellableBrowserSchedule,
  onPageVisibilityChange,
  pageIsVisible,
} from "../feed/feed";
import { browserTimezone } from "../lifecycle/creation";
import { webSenderRefusal } from "../machine/sender";
import {
  browserCallbackStorage,
  readSignInCallback,
  removeOldSignInCallbacks,
  removeSignInCallback,
  signInCallbackKey,
} from "./callbackEntries";
import type { CallbackStorage } from "./callbackEntries";
import {
  signInCancelled,
  signInFailed,
  unknownService,
  webSignInRefusal,
} from "./refusals";
import type { Refusal } from "./refusals";
import { createSandboxClient } from "./sandbox";
import type {
  AddressFetcher,
  CancellableSchedule,
  SandboxClient,
  SandboxResult,
} from "./sandbox";
import { makeSignInSecrets } from "./secrets";

const POLL_INTERVAL_MS = 1_000;
/** How long a sandbox that was made for this sign-in is given to come up. */
const HEALTH_WAIT_MS = 180_000;
/** How long a mint waits before it is sent again, when the connector refused
 * it because another mint of the account's was under way. */
const MINT_RETRY_INTERVAL_MS = 1_000;
/** How many times such a mint is sent again before its refusal is the answer. */
const MAX_MINT_RETRIES = 10;
/** How many times in a row a sandbox may give no answer about its sign-in
 * before the tab says it stopped answering. */
const MAX_UNANSWERED_POLLS = 5;

const CREDENTIALS_ADD = "credentials.add";
const BROWSER_STATE_OPERATIONS = [
  "browser-state.export",
  "browser-state.import",
];
const KEEP = "KEEP";
const DISCARD = "DISCARD";
/** What a sandbox refuses a callback with when no sign-in of its own waits
 * for it: the sign-in has ended. */
const CALLBACK_NOT_EXPECTED = "CALLBACK_NOT_EXPECTED";

/** What the flow asks of the workspace's machine. */
export interface SignInMachine {
  readonly doorway: Pick<MachineDoorway, "keptStatus">;
  readonly state: Pick<MachineState, "catalog">;
  readonly credentials: Pick<MachineCredentials, "add">;
  readonly browserState: MachineBrowserState;
}

export interface WebSignInDeps {
  readonly sandboxes: ConnectorAuthSandboxes;
  readonly machine: SignInMachine;
  /** The catalog a workspace's machine last answered, or null before it answered one. */
  readonly heldCatalog: (workspaceId: string) => MachineCatalog | null;
  /** The id of the host a workspace runs on, which a sandbox's browser takes
   * its fingerprint from. */
  readonly hostIdOf: (workspaceId: string) => Promise<string | null>;
  /** How a request reaches a sandbox, whose address is no origin of the page's. */
  readonly fetchAddress?: AddressFetcher;
  readonly timezone?: () => string | null;
  /** The release channel this browser follows, whose template a sandbox's
   * image is baked from. */
  readonly channel?: () => string;
  readonly schedule?: CancellableSchedule;
  readonly now?: () => number;
  readonly isVisible?: () => boolean;
  readonly onVisibilityChange?: (listener: () => void) => () => void;
  /** Where the callback of a sign-in in the owner's own browser waits for
   * this tab, or null for a browser that keeps none. */
  readonly callbackStorage?: CallbackStorage | null;
  /** Tells of each entry another tab of the origin wrote to that storage, by
   * its key. */
  readonly onCallbackStored?: (listener: (key: string) => void) => () => void;
  /** Draws the page again after the session it shows has changed. */
  readonly redraw?: () => void;
}

export type WebSignIn = Pick<
  MachineCredentials,
  "signIn" | "cancelSignIn" | "prepareSignIn" | "signInSession"
>;

/** A sandbox the account holds, with the session installed and no browser state. */
interface Claimed {
  readonly client: SandboxClient;
  /** The key the sandbox's store is under. */
  readonly key: string;
  /** The Screen's address, for the frame and for a tab of its own. */
  readonly screenAddress: string;
  readonly fingerprintSeed: string | null;
  readonly timezone: string | null;
  readonly signInBrowsers: readonly string[];
  /** When the claim ends, in milliseconds since the epoch. */
  readonly claimEndsAt: number;
  /** What the machine handed out of its browser. Null where its doorway
   * serves no browser state, and where it did not answer: nothing is asked
   * of such a machine afterwards either, since what it holds is not known. */
  readonly exported: BrowserStateExportAnswer | null;
}

/** One sandbox, from the mint that claims it to the request that destroys it. */
interface Run {
  readonly workspaceId: string;
  /** Whether the sandbox was begun before anyone asked for a sign-in. */
  isPreparedAhead: boolean;
  preparing: Promise<ClientResult<Claimed>>;
  /** The sandbox the run's mint answered, until it is destroyed. */
  sandboxId: string | null;
  claimed: Claimed | null;
  /** The sign-in asked for, and null until one is. */
  request: CredentialsSignInBody | null;
  serviceLabel: string;
  /** The service as the machine's catalog lists it, once that is known. */
  listed: CatalogService | null;
  registration: CatalogRegistration | null;
  /** The browser the sign-in runs in, and null until that is decided. */
  browser: SignInBrowser | null;
  /** The address of the login page of a sign-in in the owner's own browser,
   * once the sandbox has answered one the owner can be sent to. */
  authorizationUrl: string | null;
  /** The `state` of that address, which the callback of this sign-in carries. */
  callbackState: string | null;
  isLoginPageOpened: boolean;
  /** Whether the sandbox was handed the callback, and the sign-in is about
   * to end whether or not anyone looks at this tab. */
  isCallbackDelivered: boolean;
  isHandingOver: boolean;
  /** Settles the promise `signIn` answered. */
  resolve: ((result: ClientResult<CredentialsSignInAnswer>) => void) | null;
  phase: SignInPhase;
  /** Counts the steps begun, so that a step that was overtaken stops. */
  turn: number;
  expiresAt: number | null;
  /** What the person set remembering to, and null while they have set
   * nothing: the machine's own choice stands until then. */
  rememberChosen: boolean | null;
  /** Whether the sandbox is running a sign-in as far as the tab knows, so
   * that giving the sandbox up ends a browser first. */
  isSignInRunning: boolean;
  isPolling: boolean;
  /** Calls off the wait before the next poll, so that only one is ever waited on. */
  callOffPoll: (() => void) | null;
  unansweredPolls: number;
  /** What the sandbox answered of the account the sign-in stored. */
  result: SandboxResult | null;
  /** The machine as the delivery left it, once the account is stored there. */
  delivered: MachineSnapshot | null;
  failure: Refusal | null;
  retryStep: (() => void) | null;
  isEnded: boolean;
}

/** Whether the machine is to keep the sandbox's browser: what the person
 * set, and until they set anything, yes unless the machine's owner chose to
 * keep none. A machine whose owner was never asked keeps it. */
function isRememberOn(run: Run): boolean {
  return run.rememberChosen ?? run.claimed?.exported?.choice !== DISCARD;
}

/** The account a sandbox is asked to sign in to. A machine names a service's
 * unnamed default account "", which a sandbox takes as no name: it refuses an
 * empty one. */
function accountNamedToSandbox(account: string | null): string | null {
  return account === "" ? null : account;
}

/** How many bytes a base64 text holds. */
function decodedLengthOf(base64: string): number {
  const padding = base64.endsWith("==") ? 2 : base64.endsWith("=") ? 1 : 0;
  return Math.floor((base64.length * 3) / 4) - padding;
}

/** What a sign-in by a method is refused with by a sandbox that cannot run
 * that method for the service. */
function methodNotSupported(serviceLabel: string): string {
  return (
    `This workspace's sign-in browser cannot sign in to ${serviceLabel} that way yet. ` +
    "Sign in the usual way, or from Imbue Studio on a computer."
  );
}

/** Why a sandbox's answer leaves the tab without what it asked for. */
function notReached(result: Refusal): Refusal {
  if (result.status === 0) return webSignInRefusal("SANDBOX_NOT_REACHED");
  const code = refusalCodeOf(result);
  return webSignInRefusal(
    "SANDBOX_NOT_REACHED",
    `the sandbox answered HTTP ${result.status}${code === null ? "" : ` (${code})`}`,
  );
}

/** A mint the connector refused, as the web's own refusal where it has one. */
function mintRefusal(minted: Refusal): Refusal {
  const { code, message } = connectorFailureOf(minted);
  if (minted.status === 503)
    return webSignInRefusal("SANDBOX_UNAVAILABLE", message || null);
  if (minted.status === 429 && code === AUTH_SANDBOX_LIMIT_CODE)
    return webSignInRefusal("SANDBOX_LIMIT", message || null);
  return minted;
}

/** Whether the connector refused a mint because another mint of the
 * account's was under way. */
function isMintInProgress(minted: Refusal): boolean {
  return (
    minted.status === 429 &&
    connectorFailureOf(minted).code === AUTH_SANDBOX_MINT_IN_PROGRESS_CODE
  );
}

/** Whether a sandbox refused a session or a sign-in because it has one: the
 * request reached it before, and its answer did not come back. */
function isSignInUnderWay(result: RequestResult): boolean {
  const code = refusalCodeOf(result);
  return code === "SIGN_IN_RUNNING" || code === "SIGNED_IN";
}

/** The `state` of a login page's address, or null for an address the owner
 * is not sent to: one that is no `https:` address, or carries no `state` for
 * its callback to be told by. */
function callbackStateOf(authorizationUrl: string): string | null {
  let address: URL;
  try {
    address = new URL(authorizationUrl);
  } catch {
    return null;
  }
  if (address.protocol !== "https:") return null;
  const state = address.searchParams.get("state");
  return state === null || state === "" ? null : state;
}

function onBrowserStorageChange(listener: (key: string) => void): () => void {
  if (typeof window === "undefined") return () => undefined;
  const heard = (event: StorageEvent): void => {
    if (event.key !== null) listener(event.key);
  };
  window.addEventListener("storage", heard);
  return () => window.removeEventListener("storage", heard);
}

function endOf(expiresAt: string): number | null {
  const end = Date.parse(expiresAt);
  return Number.isNaN(end) ? null : end;
}

const UNREADABLE_END: Refusal = {
  ok: false,
  status: 502,
  body: { error: "The connector's answer could not be read." },
  answeredBy: "upstream",
};

export function createWebSignIn(deps: WebSignInDeps): WebSignIn {
  const schedule = deps.schedule ?? cancellableBrowserSchedule;
  const now = deps.now ?? Date.now;
  const isVisible = deps.isVisible ?? pageIsVisible;
  const redraw = deps.redraw ?? (() => undefined);
  const timezone = deps.timezone ?? browserTimezone;
  const channel = deps.channel ?? readWebChannel;
  const fetchAddress: AddressFetcher =
    deps.fetchAddress ?? ((address, init) => fetch(address, init));
  const callbackStorage =
    deps.callbackStorage === undefined ? browserCallbackStorage() : deps.callbackStorage;
  if (callbackStorage !== null) removeOldSignInCallbacks(callbackStorage, now());

  let current: Run | null = null;

  const pause = (delayMs: number): Promise<void> =>
    new Promise((resolve) => {
      schedule(resolve, delayMs);
    });

  /** Destroy the run's sandbox, ending the browser a sign-in opened in it first. */
  function release(run: Run): void {
    const sandboxId = run.sandboxId;
    if (sandboxId === null) return;
    run.sandboxId = null;
    const ended =
      run.isSignInRunning && run.claimed !== null
        ? run.claimed.client.cancelSignIn()
        : Promise.resolve();
    void ended.then(() => deps.sandboxes.remove(sandboxId));
  }

  function close(run: Run): void {
    run.isEnded = true;
    run.turn += 1;
    release(run);
    if (current === run) current = null;
  }

  /** End the run with what `signIn` answers. */
  function finish(
    run: Run,
    result: ClientResult<CredentialsSignInAnswer>,
  ): void {
    close(run);
    run.resolve?.(result);
    redraw();
  }

  function succeed(run: Run, snapshot: MachineSnapshot, account: string): void {
    finish(run, { ok: true, status: 200, body: { snapshot, account } });
  }

  function cancel(run: Run): void {
    if (run.isEnded) return;
    // The account is on the machine: only what the machine keeps of the
    // browser was still being settled.
    if (run.delivered !== null && run.result !== null) {
      succeed(run, run.delivered, run.result.account);
      return;
    }
    finish(
      run,
      run.phase === "EXPIRED"
        ? webSignInRefusal("SANDBOX_EXPIRED")
        : signInCancelled(),
    );
  }

  /** Begin a step: the phase it shows, and whether it has been overtaken since. */
  function enter(run: Run, phase: SignInPhase): () => boolean {
    run.turn += 1;
    const turn = run.turn;
    run.phase = phase;
    run.failure = null;
    run.retryStep = null;
    redraw();
    return () => run.isEnded || run.turn !== turn;
  }

  function expire(run: Run): void {
    run.turn += 1;
    release(run);
    run.claimed = null;
    run.expiresAt = null;
    run.result = null;
    run.phase = "EXPIRED";
    run.failure = webSignInRefusal("SANDBOX_EXPIRED");
    run.retryStep = () => startOver(run);
    redraw();
  }

  function fail(run: Run, failure: Refusal, retryStep: () => void): void {
    // A sandbox whose time has run out takes no step again.
    if (run.expiresAt !== null && now() >= run.expiresAt) {
      expire(run);
      return;
    }
    run.turn += 1;
    run.phase = "FAILED";
    run.failure = failure;
    run.retryStep = retryStep;
    redraw();
  }

  async function isUp(run: Run, client: SandboxClient): Promise<boolean> {
    const askedAt = now();
    for (;;) {
      const health = await client.health();
      if (run.isEnded) return false;
      if (health.ok) return true;
      if (now() - askedAt >= HEALTH_WAIT_MS) return false;
      await pause(POLL_INTERVAL_MS);
      if (run.isEnded) return false;
    }
  }

  /** Claim a sandbox. A mint the connector refused because another of the
   * account's was under way is sent again: the one in its way is most often
   * this tab's own, of a sign-in the person gave up a moment ago. */
  async function mintInTurn(
    run: Run,
    mint: AuthSandboxMint,
  ): Promise<ClientResult<AuthSandbox>> {
    for (let retries = 0; ; retries += 1) {
      const minted = await deps.sandboxes.mint(mint);
      if (
        minted.ok ||
        run.isEnded ||
        retries >= MAX_MINT_RETRIES ||
        !isMintInProgress(minted)
      )
        return minted;
      await pause(MINT_RETRY_INTERVAL_MS);
      if (run.isEnded) return signInCancelled();
    }
  }

  /** Step 1: claim a sandbox, ask the machine for its browser, wait for a
   * sandbox that was made for this claim, and give it the key. */
  async function prepare(run: Run): Promise<ClientResult<Claimed>> {
    const { workspaceId } = run;
    const status = await deps.machine.doorway.keptStatus(workspaceId);
    if (!status.ok) return status;
    const served = new Set(status.body.operations);
    // Nothing a sign-in stored could be delivered to such a machine.
    if (!served.has(CREDENTIALS_ADD))
      return webSenderRefusal("OPERATION_NOT_SERVED");
    const isBrowserKept = BROWSER_STATE_OPERATIONS.every((operation) =>
      served.has(operation),
    );
    const secrets = await makeSignInSecrets();
    const hostId = await deps.hostIdOf(workspaceId);
    if (run.isEnded) return signInCancelled();
    const zone = timezone();
    const mint: AuthSandboxMint = {
      control_token_sha256: secrets.controlTokenSha256,
      screen_token_sha256: secrets.screenTokenSha256,
      timezone: zone,
      workspace_host_id: hostId,
      channel: channel(),
    };
    const [minted, exported] = await Promise.all([
      mintInTurn(run, mint),
      isBrowserKept
        ? deps.machine.browserState.export(workspaceId, { key: secrets.key })
        : null,
    ]);
    if (!minted.ok) return mintRefusal(minted);
    const sandbox = minted.body;
    if (run.isEnded) {
      void deps.sandboxes.remove(sandbox.auth_sandbox_id);
      return signInCancelled();
    }
    run.sandboxId = sandbox.auth_sandbox_id;
    const claimEndsAt = endOf(sandbox.expires_at);
    if (claimEndsAt === null) {
      release(run);
      return UNREADABLE_END;
    }
    const client = createSandboxClient({
      controlUrl: sandbox.control_url,
      controlToken: secrets.controlToken,
      fetch: fetchAddress,
      schedule,
    });
    if (!sandbox.is_pooled && !(await isUp(run, client))) {
      if (run.isEnded) return signInCancelled();
      release(run);
      return webSignInRefusal(
        "SANDBOX_UNAVAILABLE",
        "the sandbox's services did not answer in time",
      );
    }
    const installed = await client.putSession({
      latchkey_key: secrets.key,
      browser_state: null,
      fingerprint_seed: hostId,
      timezone: zone,
    });
    if (run.isEnded) return signInCancelled();
    if (!installed.ok) {
      release(run);
      return notReached(installed);
    }
    const claimed: Claimed = {
      client,
      key: secrets.key,
      screenAddress: `${sandbox.screen_url}/?owner_token=${encodeURIComponent(secrets.screenToken)}&strip=off`,
      fingerprintSeed: hostId,
      timezone: zone,
      signInBrowsers: installed.body.signInBrowsers,
      claimEndsAt,
      exported: exported !== null && exported.ok ? exported.body : null,
    };
    run.claimed = claimed;
    redraw();
    return { ok: true, status: 200, body: claimed };
  }

  function begin(workspaceId: string, isPreparedAhead: boolean): Run {
    const run: Run = {
      workspaceId,
      isPreparedAhead,
      // Set below: preparing names the run.
      preparing: null as unknown as Promise<ClientResult<Claimed>>,
      sandboxId: null,
      claimed: null,
      request: null,
      serviceLabel: "",
      listed: null,
      registration: null,
      browser: null,
      authorizationUrl: null,
      callbackState: null,
      isLoginPageOpened: false,
      isCallbackDelivered: false,
      isHandingOver: false,
      resolve: null,
      phase: "PREPARING",
      turn: 0,
      expiresAt: null,
      rememberChosen: null,
      isSignInRunning: false,
      isPolling: false,
      callOffPoll: null,
      unansweredPolls: 0,
      result: null,
      delivered: null,
      failure: null,
      retryStep: null,
      isEnded: false,
    };
    run.preparing = prepare(run);
    return run;
  }

  /** Begin on a sandbox for a sign-in nobody has asked for yet. */
  function beginAhead(workspaceId: string): Run {
    const run = begin(workspaceId, true);
    void run.preparing.then((prepared) => {
      if (run.isEnded || run.request !== null) return;
      // Nothing is shown of a sandbox that could not be made ready: the
      // sign-in, when it is asked for, prepares another.
      if (!prepared.ok) {
        close(run);
        redraw();
        return;
      }
      schedule(
        () => {
          if (run.request === null) cancel(run);
        },
        Math.max(0, prepared.body.claimEndsAt - now()),
      );
    });
    return run;
  }

  /** The service as the machine's catalog lists it: in the catalog held,
   * else in one read now. */
  async function serviceOf(
    workspaceId: string,
    name: string,
  ): Promise<ClientResult<CatalogService>> {
    const listedIn = (catalog: MachineCatalog | null) =>
      catalog?.services.find((service) => service.name === name) ?? null;
    const held = listedIn(deps.heldCatalog(workspaceId));
    if (held !== null) return { ok: true, status: 200, body: held };
    const read = await deps.machine.state.catalog(workspaceId);
    if (!read.ok) return read;
    const listed = listedIn(read.body);
    return listed === null
      ? unknownService(name)
      : { ok: true, status: read.status, body: listed };
  }

  function armExpiry(run: Run, expiresAt: number): void {
    run.expiresAt = expiresAt;
    schedule(() => checkExpiry(run), Math.max(0, expiresAt - now()));
  }

  /** Act on a session whose time has run out. A sign-in that is being
   * followed is asked once more first: it may have succeeded meanwhile. */
  function checkExpiry(run: Run): void {
    if (run.isEnded || run.expiresAt === null || now() < run.expiresAt) return;
    if (run.phase === "SIGNING_IN") void poll(run);
    else if (run.phase === "PREPARING" || run.phase === "FAILED") expire(run);
  }

  /** Step 2: start the session's clock, give the sandbox the browser the
   * machine handed out, and tell it which service to sign in to. A sign-in
   * in the owner's own browser runs with the session the sandbox was given
   * while it was made ready, which holds no browser. */
  async function startSession(run: Run): Promise<void> {
    const { claimed, request, sandboxId, browser } = run;
    if (claimed === null || request === null || sandboxId === null || browser === null) return;
    const isStale = enter(run, "PREPARING");
    const again = (): void => void startSession(run);
    const started = await deps.sandboxes.start(sandboxId);
    if (isStale()) return;
    if (!started.ok) {
      if (started.status === 404) expire(run);
      else fail(run, started, again);
      return;
    }
    const expiresAt = endOf(started.body.expires_at);
    if (expiresAt === null) {
      fail(run, UNREADABLE_END, again);
      return;
    }
    armExpiry(run, expiresAt);
    run.authorizationUrl = null;
    run.callbackState = null;
    run.isLoginPageOpened = false;
    run.isCallbackDelivered = false;
    redraw();
    let isSessionInstalled = true;
    if (browser === "SANDBOX") {
      const installed = await claimed.client.putSession({
        latchkey_key: claimed.key,
        // A new account is signed in to in an empty browser, so that it is not
        // bound to the session another account left behind.
        browser_state: request.is_new_account
          ? null
          : (claimed.exported?.browser_state ?? null),
        fingerprint_seed: claimed.fingerprintSeed,
        timezone: claimed.timezone,
      });
      if (isStale()) return;
      if (!installed.ok && !isSignInUnderWay(installed)) {
        fail(run, notReached(installed), again);
        return;
      }
      isSessionInstalled = installed.ok;
    }
    if (isSessionInstalled) {
      const asked = await claimed.client.startSignIn({
        service: request.service,
        account: accountNamedToSandbox(request.account),
        is_new_account: request.is_new_account,
        registration: run.registration,
        method: request.method,
        browser,
      });
      if (isStale()) return;
      if (!asked.ok && !isSignInUnderWay(asked)) {
        fail(run, notReached(asked), again);
        return;
      }
    }
    run.isSignInRunning = true;
    follow(run);
  }

  /** Step 3: ask the sandbox how the sign-in stands, until it has ended. */
  function follow(run: Run): void {
    run.unansweredPolls = 0;
    enter(run, "SIGNING_IN");
    void poll(run);
  }

  function pollLater(run: Run, turn: number): void {
    // A tab nobody sees asks nothing: it asks at once when it is seen again.
    // Once the callback was handed over it asks all the same: the owner is
    // in the tab they logged in with, and the account is handed to the
    // machine before they come back.
    if (!isVisible() && !run.isCallbackDelivered) return;
    run.callOffPoll?.();
    run.callOffPoll = schedule(() => {
      if (run.turn === turn) void poll(run);
    }, POLL_INTERVAL_MS);
  }

  async function poll(run: Run): Promise<void> {
    const { claimed, sandboxId, turn } = run;
    if (
      run.isEnded ||
      run.phase !== "SIGNING_IN" ||
      run.isPolling ||
      claimed === null ||
      sandboxId === null
    )
      return;
    const isStale = (): boolean => run.isEnded || run.turn !== turn;
    run.isPolling = true;
    try {
      const status = await claimed.client.signInStatus();
      if (isStale()) return;
      const isTimeUp = run.expiresAt !== null && now() >= run.expiresAt;
      if (!status.ok) {
        run.unansweredPolls += 1;
        if (isTimeUp) {
          expire(run);
          return;
        }
        if (run.unansweredPolls < MAX_UNANSWERED_POLLS) {
          pollLater(run, turn);
          return;
        }
        // A sandbox that is gone is told from one that cannot be reached by
        // what the connector says of it.
        const kept = await deps.sandboxes.get(sandboxId);
        if (isStale()) return;
        const isGone =
          kept.status === 404 ||
          (kept.ok && kept.body.state === AUTH_SANDBOX_DESTROYED);
        if (isGone) expire(run);
        else fail(run, notReached(status), () => follow(run));
        return;
      }
      run.unansweredPolls = 0;
      const { state, detail, authorizationUrl } = status.body;
      run.isSignInRunning = state === "RUNNING";
      if (state === "SUCCEEDED") {
        void deliver(run);
      } else if (state === "FAILED") {
        fail(run, signInFailed(detail), () => void startSession(run));
      } else if (state === "CANCELLED") {
        finish(run, signInCancelled());
      } else if (state === "IDLE") {
        // The sandbox's service started again, and what it was running is lost.
        fail(
          run,
          signInFailed(
            "The sign-in browser restarted before the sign-in ended.",
          ),
          () => void startSession(run),
        );
      } else if (isTimeUp) {
        expire(run);
      } else {
        if (run.browser === "OWN" && run.authorizationUrl === null && authorizationUrl !== null) {
          const callbackState = callbackStateOf(authorizationUrl);
          if (callbackState === null) {
            // Nothing is opened. The login the sandbox waits on is ended, so
            // that trying again starts another.
            await claimed.client.cancelSignIn();
            if (isStale()) return;
            run.isSignInRunning = false;
            fail(
              run,
              signInFailed("The sign-in page's address is not one a browser can be sent to."),
              () => void startSession(run),
            );
            return;
          }
          run.authorizationUrl = authorizationUrl;
          run.callbackState = callbackState;
          redraw();
        }
        void handOver(run);
        pollLater(run, turn);
      }
    } finally {
      run.isPolling = false;
    }
  }

  /** Hand the sandbox the callback the owner's login left for this sign-in,
   * if it has left one. An entry the sandbox has answered for is removed; one
   * whose answer did not arrive is left for the next look. */
  async function handOver(run: Run): Promise<void> {
    const { claimed, callbackState, turn } = run;
    if (
      run.isEnded ||
      run.phase !== "SIGNING_IN" ||
      run.isHandingOver ||
      claimed === null ||
      callbackState === null ||
      callbackStorage === null
    )
      return;
    const callback = readSignInCallback(callbackStorage, callbackState);
    if (callback === null) return;
    run.isHandingOver = true;
    try {
      const delivered = await claimed.client.deliverCallback(callback.parameters);
      if (!delivered.ok && refusalCodeOf(delivered) !== CALLBACK_NOT_EXPECTED) return;
      removeSignInCallback(callbackStorage, callbackState);
      if (run.isEnded || run.turn !== turn) return;
      run.isCallbackDelivered = true;
      void poll(run);
    } finally {
      run.isHandingOver = false;
    }
  }

  /** Step 4: read the account the sign-in stored, and hand it to the machine. */
  async function deliver(run: Run): Promise<void> {
    const { claimed, request } = run;
    if (claimed === null || request === null) return;
    const isStale = enter(run, "DELIVERING");
    const again = (): void => void deliver(run);
    if (run.result === null) {
      const read = await claimed.client.result();
      if (isStale()) return;
      if (!read.ok) {
        fail(run, notReached(read), again);
        return;
      }
      run.result = read.body;
    }
    const { account, bundle } = run.result;
    const added = await deps.machine.credentials.add(run.workspaceId, {
      service: request.service,
      account,
      bundle: {
        store: bundle.store,
        data_format_version: bundle.data_format_version,
        key: claimed.key,
      },
    });
    if (isStale()) return;
    if (!added.ok) {
      fail(run, added, again);
      return;
    }
    run.delivered = added.body.snapshot;
    // No browser ran in the sandbox, so the machine's browser and its choice
    // stay as they were.
    if (run.browser === "OWN") succeed(run, added.body.snapshot, account);
    else await remember(run, claimed, request, added.body.snapshot, account);
  }

  /** Step 5: have the machine keep the sandbox's browser, or keep none. A
   * failure here fails nothing: the account is stored. */
  async function remember(
    run: Run,
    claimed: Claimed,
    request: CredentialsSignInBody,
    snapshot: MachineSnapshot,
    account: string,
  ): Promise<void> {
    const { exported } = claimed;
    if (request.is_new_account || exported === null) {
      succeed(run, snapshot, account);
      return;
    }
    const isStale = enter(run, "REMEMBERING");
    const browserState = deps.machine.browserState;
    // What the machine keeps of the browser is settled on a best effort: the
    // account is stored either way, and a browser that could not be kept or
    // forgotten is a line in the console, not a sentence for the person
    // (specs/sign-in-layer-cleanup/spec.md, D15).
    if (isRememberOn(run)) {
      const left = await claimed.client.browserState();
      if (isStale()) return;
      const state = left.ok ? left.body.browser_state : null;
      if (!left.ok) {
        console.warn(
          "The sign-in browser was not remembered: the sandbox's browser state could not be read",
          left,
        );
      } else if (state === null) {
        console.warn(
          "The sign-in browser was not remembered: the sandbox handed out no browser state",
        );
      } else if (decodedLengthOf(state) > BROWSER_STATE_TAKE_BACK_LIMIT_BYTES) {
        console.warn(
          "The sign-in browser was not remembered: it holds more than a workspace takes back",
        );
      } else {
        const taken = await browserState.import(run.workspaceId, {
          key: claimed.key,
          browser_state: state,
        });
        if (isStale()) return;
        if (!taken.ok)
          console.warn(
            "The sign-in browser was not remembered: the workspace refused it",
            taken,
          );
      }
    } else if (exported.choice !== DISCARD) {
      const forgotten = await browserState.import(run.workspaceId, {
        key: claimed.key,
        browser_state: null,
      });
      if (isStale()) return;
      // A machine that kept none has none to forget, whatever it answered.
      if (!forgotten.ok && exported.choice === KEEP)
        console.warn(
          "The workspace could not be told to forget its sign-in browser",
          forgotten,
        );
    }
    succeed(run, snapshot, account);
  }

  /** Carry a sign-in that was asked for from its sandbox to its end. */
  async function drive(
    run: Run,
    request: CredentialsSignInBody,
  ): Promise<void> {
    const listing = serviceOf(run.workspaceId, request.service);
    // The layer names the service as soon as the catalog does, while the
    // sandbox may still be on its way.
    void listing.then((listed) => {
      if (run.isEnded || !listed.ok) return;
      run.listed = listed.body;
      run.serviceLabel = listed.body.display_name;
      redraw();
    });
    const [begun, service] = await Promise.all([run.preparing, listing]);
    if (run.isEnded) return;
    let prepared = begun;
    if (!service.ok) {
      finish(run, service);
      return;
    }
    run.registration = service.body.registration;
    if (!prepared.ok && run.isPreparedAhead) {
      // What was begun ahead failed where nobody saw it, so it is tried once
      // more now that somebody waits.
      run.isPreparedAhead = false;
      run.preparing = prepare(run);
      prepared = await run.preparing;
      if (run.isEnded) return;
    }
    if (!prepared.ok) {
      finish(run, prepared);
      return;
    }
    run.browser = signInBrowserFor({
      offeredBrowsers: prepared.body.signInBrowsers,
      service: service.body,
      isNewAccount: request.is_new_account,
      method: request.method,
    });
    if (request.method !== null) {
      // A sandbox from before methods takes the request all the same, and
      // runs the service's own sign-in in the method's place.
      const health = await prepared.body.client.health();
      if (run.isEnded) return;
      if (!health.ok) {
        finish(run, notReached(health));
        return;
      }
      const methods = ownValue(health.body.signInMethodsByService, request.service) ?? [];
      if (!methods.includes(request.method)) {
        finish(run, signInFailed(methodNotSupported(run.serviceLabel)));
        return;
      }
    }
    await startSession(run);
  }

  /** Begin again in another sandbox, for the same sign-in. */
  function startOver(run: Run): void {
    const { request, resolve } = run;
    if (run.isEnded || request === null) return;
    run.resolve = null;
    close(run);
    const next = begin(run.workspaceId, false);
    next.request = request;
    next.serviceLabel = run.serviceLabel;
    next.listed = run.listed;
    next.resolve = resolve;
    next.rememberChosen = run.rememberChosen;
    current = next;
    redraw();
    void drive(next, request);
  }

  function rememberOf(run: Run): SignInRemember | null {
    if (
      run.request === null ||
      run.request.is_new_account ||
      run.claimed === null ||
      run.claimed.exported === null
    )
      return null;
    return {
      isOn: isRememberOn(run),
      set: (isOn) => {
        if (run.isEnded || run.phase === "REMEMBERING") return;
        run.rememberChosen = isOn;
        redraw();
      },
    };
  }

  /** The browser the layer is drawn for: the one the sign-in runs in, and
   * until that is decided the one it will run in if the sandbox, which may
   * not have answered yet, offers it. A sandbox made ready for a sign-in
   * nobody has asked for is drawn for its own browser, which it loads out of
   * sight. */
  function shownBrowserOf(run: Run): SignInBrowser {
    if (run.browser !== null) return run.browser;
    if (run.request === null || run.listed === null) return "SANDBOX";
    return signInBrowserFor({
      offeredBrowsers: run.claimed?.signInBrowsers ?? SIGN_IN_BROWSERS,
      service: run.listed,
      isNewAccount: run.request.is_new_account,
      method: run.request.method,
    });
  }

  function sessionOf(run: Run): SignInSession {
    const isOwnBrowser = shownBrowserOf(run) === "OWN";
    const address = isOwnBrowser ? null : (run.claimed?.screenAddress ?? null);
    return {
      service: run.request === null ? null : run.serviceLabel,
      phase: run.phase,
      frameUrl: address,
      tabUrl: address,
      expiresAt: run.expiresAt,
      remember: isOwnBrowser ? null : rememberOf(run),
      ownBrowser: isOwnBrowser
        ? {
            url: run.authorizationUrl,
            isOpened: run.isLoginPageOpened,
            markOpened: () => {
              if (run.isEnded) return;
              run.isLoginPageOpened = true;
              redraw();
            },
          }
        : null,
      failure: run.failure,
      retry: () => {
        const step = run.retryStep;
        if (run.isEnded || step === null) return;
        run.retryStep = null;
        step();
      },
      cancel: () => cancel(run),
    };
  }

  (deps.onVisibilityChange ?? onPageVisibilityChange)(() => {
    const run = current;
    if (run === null || !isVisible()) return;
    if (run.expiresAt !== null && now() >= run.expiresAt) {
      checkExpiry(run);
      return;
    }
    void handOver(run);
    void poll(run);
  });

  // Every tab of the origin hears of every entry: each takes only the one
  // under the `state` of its own sign-in.
  (deps.onCallbackStored ?? onBrowserStorageChange)((key) => {
    const run = current;
    if (run === null || run.callbackState === null) return;
    if (key === signInCallbackKey(run.callbackState)) void handOver(run);
  });

  return {
    signIn(workspaceId, request) {
      if (current !== null && current.request !== null)
        return Promise.resolve(
          signInFailed("Another sign-in is under way in this tab."),
        );
      let run = current;
      const isUsable =
        run !== null &&
        run.workspaceId === workspaceId &&
        (run.claimed === null || now() < run.claimed.claimEndsAt);
      if (run !== null && !isUsable) {
        cancel(run);
        run = null;
      }
      const asked = run ?? begin(workspaceId, false);
      current = asked;
      asked.request = request;
      asked.listed =
        deps
          .heldCatalog(workspaceId)
          ?.services.find((service) => service.name === request.service) ?? null;
      asked.serviceLabel = asked.listed?.display_name ?? request.service;
      return new Promise((resolve) => {
        asked.resolve = resolve;
        redraw();
        void drive(asked, request);
      });
    },
    cancelSignIn(workspaceId) {
      const run = current;
      if (
        run !== null &&
        run.workspaceId === workspaceId &&
        run.request !== null
      )
        cancel(run);
      return Promise.resolve({ ok: true, status: 200, body: {} });
    },
    prepareSignIn(workspaceId) {
      const run = current;
      if (run !== null) {
        if (run.request !== null || run.workspaceId === workspaceId) return;
        cancel(run);
      }
      current = beginAhead(workspaceId);
    },
    signInSession() {
      const run = current;
      return run === null ? null : sessionOf(run);
    },
  };
}
