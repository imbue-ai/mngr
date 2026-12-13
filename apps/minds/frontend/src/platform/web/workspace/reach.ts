// How the web reaches a workspace: at its share address, from the page
// itself, and never through the connector.
//
// The connector's share status names the workspace's domain and the label
// its shell is entered through, and the share gateway's `/_health` on that
// address answers the owner the label of every service. The only credential a
// request from this page carries is the gateway's partitioned session cookie,
// which the browser stores only when the gateway's sign-in handoff ran inside
// a frame of this page. So before the first request to a workspace this
// module asks `/_health` whether the browser is the owner there, and when it
// is not, loads an address of the workspace in a frame nobody sees, which
// runs the handoff, and asks again until it is or the time is up.
//
// A browser in which the handoff runs and the session still does not arrive
// does not carry such a cookie at all. That is found once and holds for every
// workspace, so from then on no handoff is run and no request is sent to any
// of them but `/_health`, whose answer as the owner takes the verdict back.
//
// A workspace's machine is reached through the same gateway, at an origin of
// its own: the doorway's signed listener, which the gateway admits for the
// owner's session alone and proxies without reading
// (specs/web-desktop-consolidation/phase_9_signed_path.md).

import type { components } from "../../../generated/connector";
import { connectorResult, createConnectorApi } from "../../connector/api";
import { browserSchedule } from "../../lifecycle/operation";
import type { Schedule } from "../../lifecycle/operation";
import type { Fetcher } from "../../result";
import { WORKSPACE_SHELL_SERVICE_NAME } from "../../workspace/routes";
import type { CarrierAnswerReader } from "../../workspace/routes";
import { REFUSAL_CONTENT_TYPE } from "../signing/contract";
import { withExpectedUserId } from "./expectedUser";

/** Where a workspace with web access is reached. */
export interface WorkspaceShareAddress {
  /** The machine the connector keys the share by. */
  readonly hostId: string;
  /** The workspace's own domain: each of its services answers under a label of it. */
  readonly domain: string;
  /** The label of the service a visitor enters through, which is the shell's. */
  readonly entryLabel: string;
}

/** What asking about a workspace came to.
 *
 * - `OWNER`: this browser holds the owner's session there.
 * - `NO_SESSION`: the workspace's gateway answers, and this browser holds no
 *   session there.
 * - `NOT_OWNER`: this browser holds the session of someone who is not the owner.
 * - `NOT_ANSWERING`: the workspace has web access, and nothing answers at its
 *   address (or the address is not registered yet).
 * - `NO_WEB_ACCESS`: the workspace has no web access, so it cannot be reached
 *   from the web at all.
 * - `BROWSER_UNSUPPORTED`: this browser does not carry a workspace's session.
 * - `UNKNOWN`: where the workspace is could not be read from the connector. */
export type WorkspaceReachState =
  | "OWNER"
  | "NO_SESSION"
  | "NOT_OWNER"
  | "NOT_ANSWERING"
  | "NO_WEB_ACCESS"
  | "BROWSER_UNSUPPORTED"
  | "UNKNOWN";

/** One look at a workspace, with no handoff run. */
export interface WorkspaceReachProbe {
  readonly state: WorkspaceReachState;
  /** Null when the connector names no address for the workspace. */
  readonly address: WorkspaceShareAddress | null;
  /** Whether the workspace's shell is running behind its gateway. Null when
   * the gateway did not say, which it does only to a session. */
  readonly isShellReady: boolean | null;
  /** Whether `ensureOwner` would run the handoff there: the browser holds no
   * session, or another account's at a gateway that says whose it is. */
  readonly isHandoffDue: boolean;
  /** The label each of the workspace's services answers under, by the
   * service's name. Empty unless the state is `OWNER`. */
  readonly serviceLabels: Readonly<Record<string, string>>;
  /** Why, for a state that is not `OWNER`. */
  readonly detail: string;
}

/** Whether this browser can act on a workspace as its owner. */
export type OwnerReach =
  | {
      readonly isOwner: true;
      readonly address: WorkspaceShareAddress;
      /** The origin the workspace's own routes are served at. */
      readonly shellOrigin: string;
      /** Whether the workspace's shell is running behind its gateway. */
      readonly isShellReady: boolean;
      /** The label each of the workspace's services answers under, by the
       * service's name. */
      readonly serviceLabels: Readonly<Record<string, string>>;
      /** The origin the share gateway's own routes (`/_agent/...`) are
       * served at; null for a gateway from before it named one. */
      readonly gatewayOrigin: string | null;
      /** The origin the doorway of the workspace's machine answers at; null
       * for a gateway that names none. */
      readonly machineOrigin: string | null;
    }
  | {
      readonly isOwner: false;
      readonly state: Exclude<WorkspaceReachState, "OWNER">;
      readonly detail: string;
    };

type OwnerRefusal = Extract<OwnerReach, { readonly isOwner: false }>;

export interface OwnerReachOptions {
  /** The caller's scheduler, which the waits between the asks run on. */
  readonly schedule?: Schedule;
  /** How long the ask of who this browser is at the workspace may take;
   * `HEALTH_ASK_LIMIT_MS` for a caller that names none. */
  readonly healthAskLimitMs?: number;
  /** Answer what the workspace's gateway says of this browser and run no
   * handoff, for a caller that only asks whether the gateway answers yet. */
  readonly isHandoffHeldBack?: boolean;
}

/** The share addresses learned so far, which are read without waiting. */
export interface WorkspaceAddressBook {
  get(workspaceId: string): WorkspaceShareAddress | null;
  all(): ReadonlyMap<string, WorkspaceShareAddress>;
  /** Take an address learned some other way: the answer to a create. */
  learn(workspaceId: string, address: WorkspaceShareAddress): void;
}

/** The check that this browser carries a workspace's session at all. */
export interface BrowserCheck {
  /** Whether every workspace is one this browser cannot act on. */
  isUnsupported(): boolean;
  /** Call `listener` once, when the browser is first found unsupported; at
   * once when it already was. Answers a function that takes the listener off. */
  onUnsupported(listener: () => void): () => void;
}

export interface WorkspaceReach {
  /** Ask the connector where the workspace is and its gateway who this
   * browser is there. Runs no handoff, so it is what a poll asks. */
  probe(workspaceId: string): Promise<WorkspaceReachProbe>;
  /** Make this browser the workspace's owner there: ask, and when it is not,
   * run the handoff in a frame nobody sees and ask again until it is or
   * `HANDOFF_LIMIT_MS` have passed. */
  ensureOwner(
    workspaceId: string,
    options?: OwnerReachOptions,
  ): Promise<OwnerReach>;
  /** How a request reaches the workspace's shell, for `createWorkspaceRoutes`.
   * The fetcher throws, with the reason as its message, when the workspace
   * cannot be reached as its owner. */
  shellFetcher(workspaceId: string): Fetcher;
  /** How a request reaches the share gateway's own routes (`/_agent/...`),
   * which answer at an origin of their own. The fetcher throws, with the
   * reason as its message, when the workspace cannot be reached as its owner
   * or its gateway names no such origin. */
  gatewayFetcher(workspaceId: string): Fetcher;
  /** How a signed request reaches the doorway of the workspace's machine,
   * through the share gateway. The fetcher throws `NoMachineOriginError` for
   * a workspace whose gateway names no machine origin or that has no web
   * access, and any other error, with the reason as its message, when the
   * workspace cannot be reached as its owner. */
  machineFetcher(workspaceId: string): Fetcher;
  /** The origin the doorway of the workspace's machine answers at, asked for
   * when it is not known. Throws as the machine fetcher does. */
  findMachineOrigin(workspaceId: string): Promise<string>;
  /** The origin of the gateway's own routes as last learned, without
   * asking; null until a request has learned it. */
  gatewayOriginOf(workspaceId: string): string | null;
  /** When a response is the gateway's own and not the workspace's, for
   * `createWorkspaceRoutes`. */
  readonly carriersOwnAnswer: CarrierAnswerReader;
  readonly addresses: WorkspaceAddressBook;
  readonly browser: BrowserCheck;
  /** Drop what is kept about a workspace: it was destroyed, or shared anew. */
  forget(workspaceId: string): void;
}

export interface WorkspaceReachDeps {
  /** Reaches the connector as the signed-in account. */
  readonly connector: Fetcher;
  /** The machine (`host-...`) a workspace runs on, or null for a workspace
   * the account has no machine for. */
  readonly hostIdOf: (workspaceId: string) => Promise<string | null>;
  /** The page's account, which the handoff's frame names (expectedUser.ts);
   * "" when none is signed in. */
  readonly accountId: () => string;
  /** Sends a request to a workspace's own origin. The running app's is the
   * global `fetch`, read when a request is sent. */
  readonly fetchWorkspace?: (
    url: string,
    init: RequestInit,
  ) => Promise<Response>;
  /** Loads an address in a frame nobody sees, and answers a function that
   * takes the frame away. */
  readonly openHiddenFrame?: (url: string) => () => void;
  /** What the waits run on when a caller hands none. */
  readonly schedule?: Schedule;
  /** A signal that ends a request after `milliseconds`. The running app's
   * is the browser's own timer. */
  readonly askLimit?: (milliseconds: number) => AbortSignal;
  readonly now?: () => number;
}

/** How long the handoff is given before the browser is asked about. */
export const HANDOFF_LIMIT_MS = 30_000;
/** How long after the frame is opened, and after each ask, the next ask waits. */
export const HANDOFF_ASK_INTERVAL_MS = 1000;
/** How long one ask of a workspace's gateway may take. An ask that is
 * accepted and never answered would otherwise outlast the handoff's limit,
 * and hold up whoever reads every workspace in turn. */
export const HEALTH_ASK_LIMIT_MS = 10_000;
/** How long one request to a workspace's routes may take, which is what the
 * desktop's backend gives a request it passes on to a workspace
 * (`_UPSTREAM_TIMEOUT_SECONDS` in its ui_api_passthrough.py). A request that
 * is accepted and never answered would otherwise hold up, for as long as the
 * tab lives, whoever waits on it: the reads of that workspace's update and
 * backup state, and the supply of its storage. */
export const WORKSPACE_REQUEST_LIMIT_MS = 60_000;
/** How long a share address is used before the connector is asked again. */
export const SHARE_ADDRESS_KEPT_MS = 60_000;

/** The shell's light route the hidden frame loads: once the handoff is done
 * the frame holds a few bytes and not the workspace's whole page. */
export const HANDOFF_FRAME_PATH = "/api/health";

// The page cannot tell why a handoff left the browser with no session, so
// the sentence says what happened and names the usual cause as one.
export const UNSUPPORTED_BROWSER_SENTENCE =
  "Imbue Studio could not sign this browser in to your workspaces from this page, so it cannot act on them here. A browser that blocks the cookie a workspace's session is kept in does this: try Google Chrome, or open the workspace in a tab of its own.";

const NO_WEB_ACCESS_SENTENCE =
  "This workspace has no web access, so it is managed from the Imbue Studio desktop app.";
const NOT_ANSWERING_SENTENCE = "The workspace is not answering.";
const NO_SESSION_SENTENCE =
  "This browser is not signed in to the workspace. Sign in to Imbue Studio again, then retry.";
const NOT_OWNER_SENTENCE =
  "This browser is signed in to the workspace as someone other than its owner.";

/** The name the share gateway lists the machine origin under, among its
 * services. */
export const MACHINE_SERVICE_NAME = "machine";

const NO_MACHINE_ORIGIN_SENTENCE =
  "this workspace's share gateway names no address for its machine";

const HEALTH_PATH = "/_health";
const SHARE_ACTIVE_STATE = "active";
const HTTP_NO_CONTENT = 204;
const HTTP_UNAUTHORIZED = 401;
const HTTP_NOT_FOUND = 404;

/** What an origin of a workspace admits from this page's origin. */
interface Admitted {
  readonly methods: ReadonlySet<string>;
  readonly headers: ReadonlySet<string>;
}

const SIMPLE_HEADERS = ["accept", "accept-language", "content-language"];

// What the share gateway admits for the workspace's own routes: these
// methods, and `Content-Type` beside the headers a browser asks no
// permission for.
const ADMITTED_BY_WORKSPACE: Admitted = {
  methods: new Set(["GET", "POST", "PUT", "PATCH", "DELETE"]),
  headers: new Set([...SIMPLE_HEADERS, "content-type"]),
};
// What it admits for the machine origin: the two methods of the signed
// listener, and the headers a signed request carries.
const ADMITTED_BY_MACHINE: Admitted = {
  methods: new Set(["GET", "POST"]),
  headers: new Set([
    ...SIMPLE_HEADERS,
    "content-type",
    "content-digest",
    "signature",
    "signature-input",
    "x-exec-audience",
    "x-exec-public-key",
  ]),
};
// The statuses of the pages the gateway answers itself: a visitor who is not
// admitted, and a service that is not up.
const GATEWAY_PAGE_STATUSES: readonly number[] = [403, 502, 503];

type ShareStatus = components["schemas"]["ShareStatusDocument"];

type ShareRead =
  | { readonly kind: "ADDRESS"; readonly address: WorkspaceShareAddress }
  | {
      readonly kind: Exclude<
        WorkspaceReachState,
        "OWNER" | "NO_SESSION" | "NOT_OWNER" | "BROWSER_UNSUPPORTED"
      >;
      readonly detail: string;
    };

type HealthAnswer =
  | { readonly kind: "UNREACHABLE" }
  | { readonly kind: "NO_SESSION" }
  | {
      readonly kind: "SESSION";
      readonly isOwner: boolean;
      /** Whose session it is, as a gateway that reads the account a frame
       * names says; null from an older one. */
      readonly userId: string | null;
      readonly isShellReady: boolean;
      readonly serviceLabels: Readonly<Record<string, string>>;
      readonly gatewayOrigin: string | null;
      readonly machineOrigin: string | null;
    };

/** The session a handoff signs the browser in over: none, or another account's. */
type ReplacedSession = Extract<WorkspaceReachState, "NO_SESSION" | "NOT_OWNER">;

class WorkspaceNotReachedError extends Error {}

/** A workspace has no machine origin: its share gateway names none, or the
 * workspace has no web access. */
export class NoMachineOriginError extends Error {}

function globalWorkspaceFetch(
  url: string,
  init: RequestInit,
): Promise<Response> {
  return fetch(url, init);
}

function openHiddenFrameInPage(url: string): () => void {
  const frame = document.createElement("iframe");
  frame.hidden = true;
  frame.setAttribute("aria-hidden", "true");
  frame.tabIndex = -1;
  frame.src = url;
  document.body.appendChild(frame);
  return () => frame.remove();
}

function browserAskLimit(milliseconds: number): AbortSignal {
  return AbortSignal.timeout(milliseconds);
}

function originOf(address: WorkspaceShareAddress, label: string): string {
  return `https://${label}.${address.domain}`;
}

// One hostname label, the shape the connector holds every label it stores to
// (`normalize_entry_label` in its share_discovery.py).
const ORIGIN_LABEL = /^[a-z0-9_][a-z0-9_-]{0,62}$/i;

/** Whether `value` can stand in front of a workspace's domain. A workspace's
 * gateway names its services' labels itself, and a label goes into the
 * address requests are sent to with the owner's session, so one that could
 * name another host is never used. */
function isOriginLabel(value: unknown): value is string {
  return typeof value === "string" && ORIGIN_LABEL.test(value);
}

function labelMap(value: unknown): Readonly<Record<string, string>> {
  if (value === null || typeof value !== "object" || Array.isArray(value))
    return {};
  return Object.fromEntries(
    Object.entries(value).filter((entry): entry is [string, string] =>
      isOriginLabel(entry[1]),
    ),
  );
}

/** The request as the gateway admits it from this page: with the workspace's
 * session cookie, and nothing a browser would be refused permission for. */
function admittedRequest(
  init: RequestInit | undefined,
  admitted: Admitted,
): RequestInit {
  const method = (init?.method ?? "GET").toUpperCase();
  if (!admitted.methods.has(method))
    throw new WorkspaceNotReachedError(
      `a workspace takes no ${method} request from this page`,
    );
  const headers = new Headers(init?.headers);
  const refused = [...headers.keys()].find(
    (name) => !admitted.headers.has(name),
  );
  if (refused !== undefined)
    throw new WorkspaceNotReachedError(
      `a workspace takes no ${refused} header from this page`,
    );
  return {
    method,
    headers,
    credentials: "include",
    mode: "cors",
    ...(init?.body === undefined || init.body === null
      ? {}
      : { body: init.body }),
    ...(init?.signal === undefined || init.signal === null
      ? {}
      : { signal: init.signal }),
  };
}

/** Whether a response is the gateway's refusal of this browser's session. A
 * doorway refuses a signature with the same status, under a content type of
 * its own. */
function isSessionRefused(response: Response): boolean {
  if (response.status !== HTTP_UNAUTHORIZED) return false;
  const contentType = response.headers.get("Content-Type") ?? "";
  return !contentType.startsWith(REFUSAL_CONTENT_TYPE);
}

/** Why a response is the gateway's own: it refused the session, or answered
 * one of its own pages. Null when the workspace answered. */
export function webCarriersOwnAnswer(response: Response): string | null {
  if (response.status === HTTP_UNAUTHORIZED)
    return "the workspace did not accept this browser's session";
  // A fake response in a test may carry no headers at all.
  const contentType = response.headers?.get("Content-Type") ?? "";
  return GATEWAY_PAGE_STATUSES.includes(response.status) &&
    contentType.startsWith("text/html")
    ? `the workspace's gateway answered for itself (HTTP ${response.status})`
    : null;
}

export function createWorkspaceReach(deps: WorkspaceReachDeps): WorkspaceReach {
  const api = createConnectorApi(deps.connector);
  const fetchWorkspace = deps.fetchWorkspace ?? globalWorkspaceFetch;
  const openHiddenFrame = deps.openHiddenFrame ?? openHiddenFrameInPage;
  const defaultSchedule = deps.schedule ?? browserSchedule;
  const askLimit = deps.askLimit ?? browserAskLimit;
  const now = deps.now ?? Date.now;

  const knownAddresses = new Map<string, WorkspaceShareAddress>();
  const readAt = new Map<string, number>();
  // workspace id -> the origin of the shell this browser is the owner at.
  const ownedShells = new Map<string, string>();
  // workspace id -> the origin of the gateway's own routes there.
  const ownedGateways = new Map<string, string>();
  // workspace id -> the origin its machine's doorway answers at.
  const ownedMachines = new Map<string, string>();
  const handoffs = new Map<string, Promise<OwnerReach>>();
  const unsupportedListeners = new Set<() => void>();
  let isBrowserUnsupported = false;
  // Whether any workspace has answered this browser as its owner: a browser
  // that carried one workspace's session carries them.
  let hasCarriedSession = false;

  function refusal(state: OwnerRefusal["state"], detail: string): OwnerRefusal {
    return { isOwner: false, state, detail };
  }

  function forget(workspaceId: string): void {
    knownAddresses.delete(workspaceId);
    readAt.delete(workspaceId);
    ownedShells.delete(workspaceId);
    ownedGateways.delete(workspaceId);
    ownedMachines.delete(workspaceId);
  }

  function noteUnsupported(): void {
    if (isBrowserUnsupported) return;
    isBrowserUnsupported = true;
    ownedShells.clear();
    ownedGateways.clear();
    ownedMachines.clear();
    for (const listener of [...unsupportedListeners]) listener();
    unsupportedListeners.clear();
  }

  async function readShare(workspaceId: string): Promise<ShareRead> {
    const hostId = await deps.hostIdOf(workspaceId);
    if (hostId === null)
      return {
        kind: "UNKNOWN",
        detail: "the account has no machine for this workspace",
      };
    const result = await connectorResult<ShareStatus>(
      api.GET("/shares/{host_id}/status", {
        params: { path: { host_id: hostId } },
      }),
    );
    if (!result.ok) {
      if (result.status === HTTP_NOT_FOUND) {
        forget(workspaceId);
        return { kind: "NO_WEB_ACCESS", detail: NO_WEB_ACCESS_SENTENCE };
      }
      return {
        kind: "UNKNOWN",
        detail: `the connector did not say where the workspace is (HTTP ${result.status})`,
      };
    }
    const status = result.body;
    if (status.state !== SHARE_ACTIVE_STATE) {
      forget(workspaceId);
      return { kind: "NO_WEB_ACCESS", detail: NO_WEB_ACCESS_SENTENCE };
    }
    // The label is recorded once the workspace's tunnel has claimed its
    // addresses. Until then there is nowhere to ask.
    if (status.entry_label === null || status.entry_label === "")
      return { kind: "NOT_ANSWERING", detail: NOT_ANSWERING_SENTENCE };
    const address: WorkspaceShareAddress = {
      hostId,
      domain: status.workspace_domain,
      entryLabel: status.entry_label,
    };
    knownAddresses.set(workspaceId, address);
    readAt.set(workspaceId, now());
    return { kind: "ADDRESS", address };
  }

  /** The address as kept, when it was read from the connector recently
   * enough, and as the connector now says otherwise. */
  async function shareOf(workspaceId: string): Promise<ShareRead> {
    const kept = knownAddresses.get(workspaceId);
    const at = readAt.get(workspaceId);
    if (
      kept !== undefined &&
      at !== undefined &&
      now() - at < SHARE_ADDRESS_KEPT_MS
    )
      return { kind: "ADDRESS", address: kept };
    return readShare(workspaceId);
  }

  async function askHealth(
    workspaceId: string,
    address: WorkspaceShareAddress,
    limitMs: number = HEALTH_ASK_LIMIT_MS,
  ): Promise<HealthAnswer> {
    let response: Response;
    try {
      response = await fetchWorkspace(
        `${originOf(address, address.entryLabel)}${HEALTH_PATH}`,
        {
          credentials: "include",
          mode: "cors",
          signal: askLimit(limitMs),
        },
      );
    } catch {
      return { kind: "UNREACHABLE" };
    }
    if (response.status === HTTP_NO_CONTENT) return { kind: "NO_SESSION" };
    if (!response.ok) return { kind: "UNREACHABLE" };
    const body = (await response.json().catch(() => null)) as {
      owner?: unknown;
      backend?: unknown;
      services?: unknown;
      auth_label?: unknown;
      user_id?: unknown;
    } | null;
    if (body === null || typeof body !== "object")
      return { kind: "UNREACHABLE" };
    const serviceLabels = labelMap(body.services);
    const isOwner = body.owner === true;
    const gatewayOrigin =
      isOwner && isOriginLabel(body.auth_label)
        ? originOf(address, body.auth_label)
        : null;
    if (gatewayOrigin === null) ownedGateways.delete(workspaceId);
    else ownedGateways.set(workspaceId, gatewayOrigin);
    const machineLabel = serviceLabels[MACHINE_SERVICE_NAME];
    const machineOrigin =
      isOwner && machineLabel !== undefined
        ? originOf(address, machineLabel)
        : null;
    if (machineOrigin === null) ownedMachines.delete(workspaceId);
    else ownedMachines.set(workspaceId, machineOrigin);
    if (isOwner) {
      // Evidence against an earlier verdict: the session arrived after all.
      isBrowserUnsupported = false;
      hasCarriedSession = true;
      ownedShells.set(
        workspaceId,
        originOf(
          address,
          serviceLabels[WORKSPACE_SHELL_SERVICE_NAME] ?? address.entryLabel,
        ),
      );
    } else {
      ownedShells.delete(workspaceId);
    }
    return {
      kind: "SESSION",
      userId:
        typeof body.user_id === "string" && body.user_id !== ""
          ? body.user_id
          : null,
      isOwner,
      isShellReady: body.backend === "ok",
      serviceLabels,
      gatewayOrigin,
      machineOrigin,
    };
  }

  /** What a health answer comes to with no handoff left to run. */
  function reachOf(
    workspaceId: string,
    address: WorkspaceShareAddress,
    health: HealthAnswer,
  ): OwnerReach {
    if (health.kind === "UNREACHABLE")
      return refusal("NOT_ANSWERING", NOT_ANSWERING_SENTENCE);
    if (health.kind === "NO_SESSION")
      return refusal("NO_SESSION", NO_SESSION_SENTENCE);
    if (!health.isOwner) return refusal("NOT_OWNER", NOT_OWNER_SENTENCE);
    return {
      isOwner: true,
      address,
      shellOrigin:
        ownedShells.get(workspaceId) ?? originOf(address, address.entryLabel),
      isShellReady: health.isShellReady,
      serviceLabels: health.serviceLabels,
      gatewayOrigin: health.gatewayOrigin,
      machineOrigin: health.machineOrigin,
    };
  }

  /** Ask until the handoff has done what it was run for or its time is up,
   * and answer the last thing the gateway said. One run for a browser with no
   * session is done at any session; one run over someone else's session only
   * at the owner's, since until the frame is signed in again the gateway
   * still answers the session before. */
  async function askThroughHandoff(
    workspaceId: string,
    address: WorkspaceShareAddress,
    schedule: Schedule,
    replacedState: ReplacedSession,
  ): Promise<HealthAnswer> {
    const deadline = now() + HANDOFF_LIMIT_MS;
    for (;;) {
      await new Promise<void>((resolve) =>
        schedule(resolve, HANDOFF_ASK_INTERVAL_MS),
      );
      const health = await askHealth(workspaceId, address);
      const isDone =
        health.kind === "SESSION" &&
        (replacedState === "NO_SESSION" || health.isOwner);
      if (isDone || now() >= deadline) return health;
    }
  }

  /** Sign the browser in to the workspace as the page's account, in a frame
   * nobody sees, over no session or over someone else's. */
  async function runHandoff(
    workspaceId: string,
    address: WorkspaceShareAddress,
    schedule: Schedule,
    replacedState: ReplacedSession,
  ): Promise<OwnerReach> {
    const closeFrame = openHiddenFrame(
      withExpectedUserId(
        `${originOf(address, address.entryLabel)}${HANDOFF_FRAME_PATH}`,
        deps.accountId(),
      ),
    );
    const health = await askThroughHandoff(
      workspaceId,
      address,
      schedule,
      replacedState,
    ).finally(closeFrame);
    const reached = reachOf(workspaceId, address, health);
    // A browser that held someone else's session carries the cookie, so the
    // browser check below is not one it can fail.
    if (health.kind !== "NO_SESSION" || replacedState === "NOT_OWNER")
      return reached;
    // The gateway answers and the handoff had its time. A browser that has
    // been some workspace's owner does carry such sessions, so the trouble
    // is this workspace's. Otherwise either the account is no longer signed
    // in to the connector, which the handoff relies on, or the browser did
    // not keep the session it was handed.
    if (hasCarriedSession) return reached;
    const share = await readShare(workspaceId);
    if (share.kind !== "ADDRESS") return reached;
    noteUnsupported();
    return refusal("BROWSER_UNSUPPORTED", UNSUPPORTED_BROWSER_SENTENCE);
  }

  /** What the handoff would replace at a workspace that answered `health`,
   * or null when it would change nothing. */
  function sessionToReplace(health: HealthAnswer): ReplacedSession | null {
    if (health.kind === "NO_SESSION") return "NO_SESSION";
    // A session that is another account's (one this browser was signed in to
    // before) is replaced as the page's account. Only a gateway that names
    // whose a session is reads the account a frame names, so a session an
    // older one holds is left as it is, and so is any session while the page
    // has no account to name.
    const accountId = deps.accountId();
    if (
      health.kind === "SESSION" &&
      !health.isOwner &&
      health.userId !== null &&
      accountId !== "" &&
      health.userId !== accountId
    )
      return "NOT_OWNER";
    return null;
  }

  async function reachAsOwner(
    workspaceId: string,
    schedule: Schedule,
    healthAskLimitMs: number | undefined,
    isHandoffHeldBack: boolean,
  ): Promise<OwnerReach> {
    const share = await shareOf(workspaceId);
    if (share.kind !== "ADDRESS") return refusal(share.kind, share.detail);
    const health = await askHealth(
      workspaceId,
      share.address,
      healthAskLimitMs,
    );
    const replaced = sessionToReplace(health);
    return replaced === null || isHandoffHeldBack
      ? reachOf(workspaceId, share.address, health)
      : runHandoff(workspaceId, share.address, schedule, replaced);
  }

  function ensureOwner(
    workspaceId: string,
    options?: OwnerReachOptions,
  ): Promise<OwnerReach> {
    if (isBrowserUnsupported)
      return Promise.resolve(
        refusal("BROWSER_UNSUPPORTED", UNSUPPORTED_BROWSER_SENTENCE),
      );
    // One handoff at a time for a workspace: a second caller waits on the first.
    const running = handoffs.get(workspaceId);
    if (running !== undefined) return running;
    const schedule = options?.schedule ?? defaultSchedule;
    // An ask that runs no handoff is not one a second caller waits on: that
    // caller may be owed the handoff.
    if (options?.isHandoffHeldBack === true)
      return reachAsOwner(
        workspaceId,
        schedule,
        options.healthAskLimitMs,
        true,
      );
    const started = reachAsOwner(
      workspaceId,
      schedule,
      options?.healthAskLimitMs,
      false,
    ).finally(() => {
      handoffs.delete(workspaceId);
    });
    handoffs.set(workspaceId, started);
    return started;
  }

  async function shellOriginOf(workspaceId: string): Promise<string> {
    const owned = ownedShells.get(workspaceId);
    if (owned !== undefined && !isBrowserUnsupported) return owned;
    const reach = await ensureOwner(workspaceId);
    if (!reach.isOwner) throw new WorkspaceNotReachedError(reach.detail);
    return reach.shellOrigin;
  }

  const NO_GATEWAY_ORIGIN_SENTENCE =
    "this workspace's share gateway names no address for its own routes; update the workspace from the Imbue Studio desktop app";

  async function gatewayOriginFor(workspaceId: string): Promise<string> {
    const owned = ownedGateways.get(workspaceId);
    if (owned !== undefined && !isBrowserUnsupported) return owned;
    const reach = await ensureOwner(workspaceId);
    if (!reach.isOwner) throw new WorkspaceNotReachedError(reach.detail);
    if (reach.gatewayOrigin === null)
      throw new WorkspaceNotReachedError(NO_GATEWAY_ORIGIN_SENTENCE);
    return reach.gatewayOrigin;
  }

  async function machineOriginFor(workspaceId: string): Promise<string> {
    const owned = ownedMachines.get(workspaceId);
    if (owned !== undefined && !isBrowserUnsupported) return owned;
    const reach = await ensureOwner(workspaceId);
    if (!reach.isOwner) {
      if (reach.state === "NO_WEB_ACCESS")
        throw new NoMachineOriginError(reach.detail);
      throw new WorkspaceNotReachedError(reach.detail);
    }
    if (reach.machineOrigin === null)
      throw new NoMachineOriginError(NO_MACHINE_ORIGIN_SENTENCE);
    return reach.machineOrigin;
  }

  /** Send `path` to an origin of the workspace, and once more after the
   * handoff when the gateway refuses the session. */
  function fetcherAt(
    workspaceId: string,
    originOfWorkspace: (workspaceId: string) => Promise<string>,
    forgetOrigin: () => void,
    admittedHere: Admitted = ADMITTED_BY_WORKSPACE,
  ): Fetcher {
    return async (path, init) => {
      const admitted = admittedRequest(init, admittedHere);
      const callersSignal = admitted.signal ?? null;
      const send = async (): Promise<Response> => {
        // Found first: the limit is the request's own, and finding the
        // origin can take a handoff.
        const origin = await originOfWorkspace(workspaceId);
        const limit = askLimit(WORKSPACE_REQUEST_LIMIT_MS);
        return fetchWorkspace(`${origin}${path}`, {
          ...admitted,
          signal:
            callersSignal === null
              ? limit
              : AbortSignal.any([callersSignal, limit]),
        });
      };
      const first = await send();
      if (!isSessionRefused(first)) return first;
      // The session lapsed, or the workspace was shared anew, which can move
      // it: the connector is asked where it is, the handoff is run once more,
      // and the request is sent once more.
      forgetOrigin();
      readAt.delete(workspaceId);
      const reach = await ensureOwner(workspaceId);
      if (!reach.isOwner) return first;
      return send();
    };
  }

  return {
    async probe(workspaceId) {
      const share = await readShare(workspaceId);
      if (share.kind !== "ADDRESS")
        return {
          state: share.kind,
          address: null,
          isShellReady: null,
          isHandoffDue: false,
          serviceLabels: {},
          detail: share.detail,
        };
      const health = await askHealth(workspaceId, share.address);
      const reached = reachOf(workspaceId, share.address, health);
      if (reached.isOwner)
        return {
          state: "OWNER",
          address: share.address,
          isShellReady: reached.isShellReady,
          isHandoffDue: false,
          serviceLabels: reached.serviceLabels,
          detail: "",
        };
      const refused = isBrowserUnsupported
        ? refusal("BROWSER_UNSUPPORTED", UNSUPPORTED_BROWSER_SENTENCE)
        : reached;
      return {
        state: refused.state,
        address: share.address,
        isShellReady: health.kind === "SESSION" ? health.isShellReady : null,
        isHandoffDue:
          !isBrowserUnsupported && sessionToReplace(health) !== null,
        serviceLabels: {},
        detail: refused.detail,
      };
    },

    ensureOwner,

    shellFetcher: (workspaceId) =>
      fetcherAt(workspaceId, shellOriginOf, () =>
        ownedShells.delete(workspaceId),
      ),

    gatewayFetcher: (workspaceId) =>
      fetcherAt(workspaceId, gatewayOriginFor, () =>
        ownedGateways.delete(workspaceId),
      ),

    machineFetcher: (workspaceId) =>
      fetcherAt(
        workspaceId,
        machineOriginFor,
        () => ownedMachines.delete(workspaceId),
        ADMITTED_BY_MACHINE,
      ),

    findMachineOrigin: machineOriginFor,

    gatewayOriginOf: (workspaceId) => ownedGateways.get(workspaceId) ?? null,

    carriersOwnAnswer: webCarriersOwnAnswer,

    addresses: {
      get: (workspaceId) => knownAddresses.get(workspaceId) ?? null,
      all: () => knownAddresses,
      learn(workspaceId, address) {
        knownAddresses.set(workspaceId, address);
        readAt.set(workspaceId, now());
      },
    },

    browser: {
      isUnsupported: () => isBrowserUnsupported,
      onUnsupported(listener) {
        if (isBrowserUnsupported) {
          listener();
          return () => undefined;
        }
        unsupportedListeners.add(listener);
        return () => {
          unsupportedListeners.delete(listener);
        };
      },
    },

    forget,
  };
}
