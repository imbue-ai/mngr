// The service of one sign-in sandbox, as the tab calls it: the seven routes
// of section 4.5 of
// specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md, and what
// section 4.6 of specs/web-own-browser-sign-in/spec.md adds to them for a
// sign-in in the owner's own browser.
//
// A sandbox answers at an address of its own, which is no origin of the
// page's: a request names the whole address, carries the control token
// unless it asks for the sandbox's health, never carries a cookie, and is
// given up after a time of its own, so that nothing the tab does waits on a
// sandbox that has gone.

import type { SignInBrowser } from "../../../machine/signInBrowser";
import type { CatalogRegistration, SignInMethod } from "../../machine/operations";
import { bodyFromText, jsonFromText } from "../../result";
import type { ClientResult, RequestResult } from "../../result";

/** How a request reaches an address that is not the page's own. */
export type AddressFetcher = (
  address: string,
  init: RequestInit,
) => Promise<Response>;

/** A wait that can be called off. */
export type CancellableSchedule = (
  callback: () => void,
  delayMs: number,
) => () => void;

/** What a sandbox needs before any service is named. */
export interface SandboxSession {
  /** The key the sandbox's store is under: 32 bytes, base64. */
  readonly latchkey_key: string;
  /** A `browser_state.json.enc` under that key, base64, or null for an empty browser. */
  readonly browser_state: string | null;
  readonly fingerprint_seed: string | null;
  readonly timezone: string | null;
}

export interface SandboxSessionAnswer {
  /** The browsers the sandbox runs a sign-in in. One from before it said so
   * runs its own alone, and lists none. */
  readonly signInBrowsers: readonly string[];
}

export interface SandboxSignInRequest {
  readonly service: string;
  readonly account: string | null;
  readonly is_new_account: boolean;
  /** How the machine registered the service, for one it registered itself. */
  readonly registration: CatalogRegistration | null;
  /** The way to sign in to the service in place of its own, or null for its
   * own. Asked only of a sandbox whose health lists the method for the
   * service: one from before methods ignores the field and runs the
   * service's own sign-in. */
  readonly method: SignInMethod | null;
  /** The browser the login page opens in. Asked as `OWN` only of a sandbox
   * that offers it: one from before the choice ignores the field. */
  readonly browser: SignInBrowser;
}

/** What a sandbox that is up says of itself. */
export interface SandboxHealth {
  /** The methods the sandbox can sign in to each service by, beside the
   * service's own sign-in. */
  readonly signInMethodsByService: Readonly<Record<string, readonly string[]>>;
}

export const SANDBOX_SIGN_IN_STATES = [
  "IDLE",
  "RUNNING",
  "SUCCEEDED",
  "FAILED",
  "CANCELLED",
] as const;

export type SandboxSignInState = (typeof SANDBOX_SIGN_IN_STATES)[number];

export interface SandboxSignInStatus {
  /** A word this build does not know is kept as it came. */
  readonly state: SandboxSignInState | string;
  /** The account the sign-in stored: "" is a service's unnamed default. */
  readonly account: string | null;
  /** Latchkey's reason for a sign-in that failed, where it gave one. */
  readonly detail: string | null;
  /** The address of the login page of a sign-in in the owner's own browser,
   * once latchkey has built it. Null until then, and for any other sign-in. */
  readonly authorizationUrl: string | null;
}

/** The one account a sign-in stored, and the store that holds it, under the
 * session's key. */
export interface SandboxResult {
  readonly account: string;
  readonly bundle: {
    readonly store: string;
    readonly data_format_version: string;
  };
}

export interface SandboxBrowserState {
  readonly browser_state: string | null;
}

export interface SandboxClient {
  /** Whether the sandbox's service and its Screen are both up, and what the
   * sandbox says it can do. */
  health(): Promise<ClientResult<SandboxHealth>>;
  /** Install the session, in place of one sent before. */
  putSession(session: SandboxSession): Promise<ClientResult<SandboxSessionAnswer>>;
  startSignIn(request: SandboxSignInRequest): Promise<ClientResult<unknown>>;
  signInStatus(): Promise<ClientResult<SandboxSignInStatus>>;
  cancelSignIn(): Promise<ClientResult<unknown>>;
  /** Hand the sandbox the callback of a sign-in in the owner's own browser:
   * the query the provider's redirect carried. */
  deliverCallback(parameters: string): Promise<ClientResult<unknown>>;
  result(): Promise<ClientResult<SandboxResult>>;
  browserState(): Promise<ClientResult<SandboxBrowserState>>;
}

export interface SandboxClientDeps {
  /** The bare origin the sandbox's service answers at. */
  readonly controlUrl: string;
  readonly controlToken: string;
  readonly fetch: AddressFetcher;
  readonly schedule: CancellableSchedule;
}

// How long each call may take. A session and a browser state are megabytes
// over the person's own connection, and a cancel waits for the browser to end.
const HEALTH_TIMEOUT_MS = 5_000;
const STATUS_TIMEOUT_MS = 10_000;
const START_TIMEOUT_MS = 30_000;
const CANCEL_TIMEOUT_MS = 15_000;
// The sandbox waits ten seconds on latchkey before it answers.
const CALLBACK_TIMEOUT_MS = 20_000;
const RESULT_TIMEOUT_MS = 30_000;
const SESSION_TIMEOUT_MS = 60_000;
const BROWSER_STATE_TIMEOUT_MS = 60_000;

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isStringOrNull(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

/** The status as a sandbox answered it, whose `authorization_url` one from
 * before sign-ins in the owner's own browser leaves out. */
interface AnsweredSignInStatus {
  readonly state: string;
  readonly account: string | null;
  readonly detail: string | null;
  readonly authorization_url?: string | null;
}

function isAnsweredSignInStatus(body: unknown): body is AnsweredSignInStatus {
  return (
    isRecord(body) &&
    typeof body["state"] === "string" &&
    isStringOrNull(body["account"]) &&
    isStringOrNull(body["detail"]) &&
    (body["authorization_url"] === undefined || isStringOrNull(body["authorization_url"]))
  );
}

function isResult(body: unknown): body is SandboxResult {
  if (!isRecord(body) || typeof body["account"] !== "string") return false;
  const bundle = body["bundle"];
  return (
    isRecord(bundle) &&
    typeof bundle["store"] === "string" &&
    typeof bundle["data_format_version"] === "string"
  );
}

/** What a health answer lists as the sandbox's sign-in methods: none for a
 * sandbox from before it listed any. */
function healthOf(result: RequestResult): ClientResult<SandboxHealth> {
  if (!result.ok) return result;
  const listed = isRecord(result.body) ? result.body["sign_in_methods"] : null;
  const signInMethodsByService: Record<string, string[]> = {};
  for (const [service, methods] of Object.entries(isRecord(listed) ? listed : {}))
    if (Array.isArray(methods))
      signInMethodsByService[service] = methods.filter((method): method is string => typeof method === "string");
  return { ok: true, status: result.status, body: { signInMethodsByService } };
}

/** What a session's answer lists as the sandbox's browsers: none for a
 * sandbox from before it listed any. */
function sessionAnswerOf(result: RequestResult): ClientResult<SandboxSessionAnswer> {
  if (!result.ok) return result;
  const listed = isRecord(result.body) ? result.body["sign_in_browsers"] : null;
  const signInBrowsers = Array.isArray(listed)
    ? listed.filter((browser): browser is string => typeof browser === "string")
    : [];
  return { ok: true, status: result.status, body: { signInBrowsers } };
}

function isBrowserState(body: unknown): body is SandboxBrowserState {
  return isRecord(body) && isStringOrNull(body["browser_state"]);
}

const UNANSWERED: RequestResult = {
  ok: false,
  status: 0,
  body: null,
  answeredBy: "nobody",
};

function read<T>(
  result: RequestResult,
  isShaped: (body: unknown) => body is T,
): ClientResult<T> {
  if (!result.ok) return result;
  if (!isShaped(result.body))
    return {
      ok: false,
      status: 502,
      body: { error: "The sandbox's answer could not be read." },
      answeredBy: "upstream",
    };
  return { ok: true, status: result.status, body: result.body };
}

export function createSandboxClient(deps: SandboxClientDeps): SandboxClient {
  async function answered(
    path: string,
    init: RequestInit,
    isTokenSent: boolean,
    signal: AbortSignal,
  ): Promise<RequestResult> {
    try {
      const response = await deps.fetch(`${deps.controlUrl}${path}`, {
        ...init,
        headers: {
          ...(init.body === undefined
            ? {}
            : { "Content-Type": "application/json" }),
          ...(isTokenSent
            ? { Authorization: `Bearer ${deps.controlToken}` }
            : {}),
        },
        credentials: "omit",
        signal,
      });
      const text = await response.text();
      if (response.ok)
        return {
          ok: true,
          status: response.status,
          body: jsonFromText(text),
        };
      return {
        ok: false,
        status: response.status,
        body: bodyFromText(text),
        answeredBy: "upstream",
      };
    } catch {
      return UNANSWERED;
    }
  }

  /** One call, given up after `timeoutMs`: the request is ended, and the
   * call reads as one nobody answered. */
  function call(
    path: string,
    timeoutMs: number,
    init: RequestInit = {},
    isTokenSent = true,
  ): Promise<RequestResult> {
    const controller = new AbortController();
    return new Promise<RequestResult>((resolve) => {
      const callOff = deps.schedule(() => {
        controller.abort();
        resolve(UNANSWERED);
      }, timeoutMs);
      void answered(path, init, isTokenSent, controller.signal).then(
        (result) => {
          callOff();
          resolve(result);
        },
      );
    });
  }

  const sending = (method: string, body: unknown): RequestInit => ({
    method,
    body: JSON.stringify(body),
  });

  return {
    health: async () =>
      healthOf(await call("/health", HEALTH_TIMEOUT_MS, {}, false)),
    putSession: async (session) =>
      sessionAnswerOf(await call("/session", SESSION_TIMEOUT_MS, sending("PUT", session))),
    startSignIn: (request) =>
      call("/sign-in", START_TIMEOUT_MS, sending("POST", request)),
    signInStatus: async () => {
      const answered = read(await call("/sign-in", STATUS_TIMEOUT_MS), isAnsweredSignInStatus);
      if (!answered.ok) return answered;
      const { state, account, detail, authorization_url: authorizationUrl } = answered.body;
      return {
        ok: true,
        status: answered.status,
        body: { state, account, detail, authorizationUrl: authorizationUrl ?? null },
      };
    },
    cancelSignIn: () =>
      call("/sign-in/cancel", CANCEL_TIMEOUT_MS, sending("POST", {})),
    deliverCallback: (parameters) =>
      call("/sign-in/callback", CALLBACK_TIMEOUT_MS, sending("POST", { parameters })),
    result: async () =>
      read(await call("/result", RESULT_TIMEOUT_MS), isResult),
    browserState: async () =>
      read(
        await call("/browser-state", BROWSER_STATE_TIMEOUT_MS),
        isBrowserState,
      ),
  };
}
