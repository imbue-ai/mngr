// A workspace's own routes (`/api/workspace/...` on its shell): the one
// caller every shared method sends its requests through.
//
// A workspace names the operations it serves in its status route, which is
// asked before the first operation sent to that workspace and kept for ten
// minutes at most. The desktop's backend reads the same status in Python
// (`workspace_routes.py`), and `workspace-status-cases.json` holds both
// readers to one reading of every answer. Every call answers one of these,
// which a caller must tell apart (`WorkspaceRouteReach`):
//
// - SERVED: the route answered, with a 2xx or with a refusal of its own.
// - NOT_SERVED: the workspace does not name the operation. Its template is
//   from before the route.
// - NOT_REACHED: whatever carried the request answered for itself, or no
//   answer came.
// - FAILED: the route itself answered 5xx, or with something unreadable. A
//   caller reports it and never falls back to an older path: a workspace
//   that names an operation and fails it has a fault to report.
// - NEWER_WORKSPACE: the workspace's compatibility number is higher than
//   this build knows, so nothing is sent to it.
//
// A 404 from the route of an operation the kept status names says the status
// is stale. The workspace is asked for it again and the call answers from
// that: NEWER_WORKSPACE or NOT_REACHED as for any call, FAILED when the
// workspace still names the operation, and NOT_SERVED when it no longer does.

import { bodyFromText, jsonFromText, TextResponseBody } from "../result";
import type { Fetcher, JsonObject } from "../result";

/** The shell's registered service name, whose routes these are. */
export const WORKSPACE_SHELL_SERVICE_NAME = "system_interface";

export const WORKSPACE_STATUS_PATH = "/api/workspace/status";

/** The one shape of the status document this caller reads. */
export const WORKSPACE_STATUS_SCHEMA = 1;

/** The highest compatibility number this build can work with. */
export const SUPPORTED_WORKSPACE_COMPATIBILITY = 1;

/** How long a workspace's status is kept: a workspace can be updated from
 * inside, and this bounds how long a client goes on treating it as older. */
export const WORKSPACE_STATUS_KEPT_MS = 600_000;

const HTTP_NOT_FOUND = 404;

/** The operations a workspace may serve a route for, by the name its status
 * gives each. */
export type WorkspaceOperation =
  | "sharing.read"
  | "sharing.grants.write"
  | "profile.write"
  | "timezone.write"
  | "backups.read"
  | "backups.destination.write"
  | "backups.credentials.read"
  | "backups.verification.write"
  | "backups.run.start"
  | "backups.settings.write"
  | "backups.snapshots.read"
  | "backups.export.start"
  | "backups.export.read"
  | "update.read"
  | "update.start"
  | "update.settings.write"
  | "update.schedule.write"
  | "update.schedule.cancel"
  | "update.schedule.refresh"
  | "update.skip"
  | "update.dismiss"
  | "suggestions.read"
  | "suggestions.write"
  | "cloud_connections.read"
  | "cloud_connections.write"
  | "apps.read"
  | "wallpaper.read"
  | "chats.message.send";

export type WorkspaceRouteReach =
  "SERVED" | "NOT_SERVED" | "NOT_REACHED" | "FAILED" | "NEWER_WORKSPACE";

/** How the document a workspace was handed when it was created stands. */
export interface WorkspaceInitialData {
  /** NONE when the workspace found no document and has applied none,
   * APPLIED, FAILED, or a state of a later template, which is kept as it is:
   * a state this build does not know is one that is not APPLIED, and must
   * not make the status read as a workspace from before the routes. */
  readonly state: string;
  /** Why, for FAILED; "" otherwise. */
  readonly detail: string;
  /** When it was applied, in seconds since the epoch; null unless APPLIED. */
  readonly appliedAt: number | null;
}

/** What a workspace says of itself. */
export interface WorkspaceStatus {
  /** The version of the workspace's checkout; "" when it names none. */
  readonly templateRef: string;
  readonly operations: ReadonlySet<string>;
  /** The template's compatibility number; 1 for a status without one. */
  readonly compatibility: number;
  /** Null for a template from before the initial data, which ignores the
   * document. */
  readonly initialData: WorkspaceInitialData | null;
}

/** What asking a workspace for its status came to: SERVED with a status,
 * NOT_SERVED for a shell that answers a 404 or a 200 that is no status,
 * NOT_REACHED when the workspace could not be asked or answered with any
 * other status. */
export interface WorkspaceStatusRead {
  readonly reach: "SERVED" | "NOT_SERVED" | "NOT_REACHED";
  readonly status: WorkspaceStatus | null;
  readonly failureDetail: string;
  /** Whether nothing may be done inside the workspace beyond opening it and
   * running its lifecycle: this status names a compatibility number above
   * the one this build knows, or the last status that could be read did and
   * this one is no status at all. */
  readonly isTooNew: boolean;
  /** Whether the workspace was not reached because whatever carries the
   * request refused this client's login with it. Nothing is known to be
   * wrong with the workspace then, and nothing done to it can help. */
  readonly isLoginLapsed: boolean;
}

/** Which way an operation goes for one workspace.
 *
 * - ROUTE: the workspace serves it.
 * - OLDER_TEMPLATE: the workspace's template is from before the route. A
 *   platform that keeps an older path takes it; one that has none cannot
 *   act on the workspace.
 * - NEWER_WORKSPACE: the workspace's compatibility number is higher than
 *   this build knows. Nothing is sent, and no older path is taken.
 * - NOT_REACHED: the workspace could not be asked.
 * - LOGIN_LAPSED: the workspace was not asked, for the reason
 *   `WorkspaceStatusRead.isLoginLapsed` names. Nothing sent for the
 *   workspace would be let through, an older path's requests included. */
export interface WorkspaceOperationPath {
  readonly path:
    | "ROUTE"
    | "OLDER_TEMPLATE"
    | "NEWER_WORKSPACE"
    | "NOT_REACHED"
    | "LOGIN_LAPSED";
  /** Why, for a path that is a refusal. */
  readonly failureDetail: string;
}

/** A route's own refusal of a request (a 4xx). */
export interface WorkspaceRouteRefusal {
  readonly status: number;
  /** The route's upper-case code for the refusal; "" when it gave none. */
  readonly code: string;
  /** The route's sentence about it. */
  readonly detail: string;
  readonly body: JsonObject;
}

/** What one call of a workspace route came to. */
export interface WorkspaceRouteCall<Answer> {
  readonly reach: WorkspaceRouteReach;
  /** The route's 2xx answer; null unless it gave one. */
  readonly answer: Answer | null;
  /** The HTTP status of an answer the route gave. */
  readonly status: number | null;
  /** The route's own refusal; null unless SERVED with a 4xx. */
  readonly refusal: WorkspaceRouteRefusal | null;
  /** Why the call was not reached, or how it failed. */
  readonly failureDetail: string;
  /** Whether the call was not reached for the reason
   * `WorkspaceStatusRead.isLoginLapsed` names. */
  readonly isLoginLapsed: boolean;
}

export interface WorkspaceRouteRequest {
  readonly operation: WorkspaceOperation;
  readonly method: "GET" | "PUT" | "POST" | "DELETE";
  /** The route's own path, beginning `/api/workspace/`. */
  readonly path: string;
  readonly body?: JsonObject;
  readonly query?: Readonly<Record<string, string>>;
}

export interface WorkspaceRoutes {
  /** Which operations the workspace serves, asked of it unless a kept
   * answer is young enough. `isFresh` asks the workspace whatever is kept. */
  status(
    workspaceId: string,
    options?: { readonly isFresh?: boolean },
  ): Promise<WorkspaceStatusRead>;
  /** Which way `operation` goes for the workspace: the one question a
   * platform with an older path asks before it chooses between the two. */
  pathFor(
    workspaceId: string,
    operation: WorkspaceOperation,
  ): Promise<WorkspaceOperationPath>;
  /** Call the route when the workspace serves its operation and this build
   * can work with the workspace. The answer is whatever JSON object the
   * route gave: the caller reads its fields. */
  call<Answer extends object = JsonObject>(
    workspaceId: string,
    request: WorkspaceRouteRequest,
  ): Promise<WorkspaceRouteCall<Answer>>;
  /** Drop what is kept of a workspace's status: its update finished, so it
   * may serve more than it did. */
  forgetStatus(workspaceId: string): void;
  /** How this platform's client gets current, which the refusal of a
   * workspace that is too new for it names. */
  readonly gettingCurrent: GettingCurrent;
}

/** How a client that is behind a workspace gets current: an installed app is
 * updated, and a page a server serves is reloaded. */
export type GettingCurrent = "UPDATE_APP" | "RELOAD_PAGE";

const NEWER_WORKSPACE_LEAD =
  "This workspace is on a newer version than this copy of Imbue Studio can work with.";

/** The sentence shown for a workspace on a template this build is too old
 * for, ending on what gets this platform's client current. */
export function newerWorkspaceSentence(gettingCurrent: GettingCurrent): string {
  return gettingCurrent === "UPDATE_APP"
    ? `${NEWER_WORKSPACE_LEAD} Update Imbue Studio, then try again.`
    : `${NEWER_WORKSPACE_LEAD} Reload this page, then try again.`;
}

/** An installed app's sentence. The desktop's backend says it in the same
 * words (`NEWER_WORKSPACE_SENTENCE` in `workspace_routes.py`), which
 * `test_workspace_compatibility_alignment.py` holds it to. */
export const NEWER_WORKSPACE_SENTENCE = newerWorkspaceSentence("UPDATE_APP");

function unreached<Answer>(
  reach: "NOT_SERVED" | "NOT_REACHED" | "FAILED" | "NEWER_WORKSPACE",
  failureDetail = "",
  status: number | null = null,
  isLoginLapsed = false,
): WorkspaceRouteCall<Answer> {
  return {
    reach,
    answer: null,
    status,
    refusal: null,
    failureDetail,
    isLoginLapsed,
  };
}

function isPlainObject(value: unknown): value is JsonObject {
  return (
    value !== null &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    !(value instanceof TextResponseBody)
  );
}

/** What a status in a shape this build does not read stands for: a workspace
 * too new for it. Reading it as a shell that serves nothing would send the
 * workspace the older commands, the one thing the number is there to stop. */
const STATUS_THIS_BUILD_CANNOT_READ: WorkspaceStatus = {
  templateRef: "",
  operations: new Set(),
  compatibility: Number.POSITIVE_INFINITY,
  initialData: null,
};

/** A JSON number with no fraction, which is all a schema or a compatibility
 * number may be. A string, a boolean, a fraction and a number too large to
 * be finite are not one. */
function isWholeNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value);
}

/** The status's account of the initial data: null for a status without the
 * member, undefined for a member that is not one. */
function initialDataFromBody(
  member: unknown,
): WorkspaceInitialData | null | undefined {
  if (member === undefined || member === null) return null;
  if (!isPlainObject(member)) return undefined;
  const { state, detail, applied_at } = member;
  if (typeof state !== "string" || typeof detail !== "string")
    return undefined;
  if (applied_at !== null && typeof applied_at !== "number") return undefined;
  return { state, detail, appliedAt: applied_at };
}

/** A status out of a 200's body, or null for anything that is not one. */
function statusFromBody(body: unknown): WorkspaceStatus | null {
  if (!isPlainObject(body) || !("schema" in body)) return null;
  const { schema, template_ref, operations, compatibility, initial_data } =
    body;
  if (!isWholeNumber(schema) || schema > WORKSPACE_STATUS_SCHEMA)
    return STATUS_THIS_BUILD_CANNOT_READ;
  if (schema !== WORKSPACE_STATUS_SCHEMA) return null;
  if (compatibility !== undefined && !isWholeNumber(compatibility))
    return STATUS_THIS_BUILD_CANNOT_READ;
  // A higher number decides whatever else the status holds: a template that
  // raised it may have changed the shape of the rest.
  const unread =
    compatibility !== undefined &&
    compatibility > SUPPORTED_WORKSPACE_COMPATIBILITY
      ? STATUS_THIS_BUILD_CANNOT_READ
      : null;
  if (
    !Array.isArray(operations) ||
    !operations.every((name) => typeof name === "string")
  )
    return unread;
  if (template_ref !== undefined && typeof template_ref !== "string")
    return unread;
  const initialData = initialDataFromBody(initial_data);
  if (initialData === undefined) return unread;
  return {
    templateRef: template_ref ?? "",
    operations: new Set(operations as string[]),
    compatibility: compatibility ?? 1,
    initialData,
  };
}

function detailFromBody(text: string, status: number): string {
  const body = bodyFromText(text);
  if (body !== null) {
    const { detail, error } = body as { detail?: unknown; error?: unknown };
    if (typeof detail === "string" && detail !== "") return detail;
    if (typeof error === "string" && error !== "") return error;
  }
  return `HTTP ${status}`;
}

interface Answered {
  readonly status: number;
  readonly text: string;
}

/** What a carrier answers of a request it would not pass on because the
 * workspace is too new for this build. The carrier may know so before this
 * caller does, which keeps a workspace's status for a while. */
export const CARRIER_REFUSED_NEWER_WORKSPACE: unique symbol = Symbol(
  "the carrier refused a workspace that is too new",
);

/** What a carrier answers of a request it would not pass on because this
 * client's login with the carrier has lapsed. */
export const CARRIER_REFUSED_LOGIN: unique symbol = Symbol(
  "the carrier refused this client's login",
);

const LOGIN_LAPSED_DETAIL =
  "this client's login with what carries the request has lapsed";

export type CarriersOwnAnswer =
  | string
  | typeof CARRIER_REFUSED_NEWER_WORKSPACE
  | typeof CARRIER_REFUSED_LOGIN
  | null;

/** Why a response is the carrier's own and not the workspace's, or null when
 * the workspace answered. */
export type CarrierAnswerReader = (
  response: Response,
) => CarriersOwnAnswer | Promise<CarriersOwnAnswer>;

/** `shellFetcher` answers how a request reaches the shell of one workspace.
 * `carriersOwnAnswer` says when a response came from whatever carried the
 * request, so that it reads as a workspace that was not reached.
 * `gettingCurrent` is how the platform's client gets current. */
export function createWorkspaceRoutes(
  shellFetcher: (workspaceId: string) => Fetcher,
  carriersOwnAnswer: CarrierAnswerReader,
  gettingCurrent: GettingCurrent,
  now: () => number = Date.now,
): WorkspaceRoutes {
  const tooNewSentence = newerWorkspaceSentence(gettingCurrent);
  // workspace id -> when it was read, and the status (null for a shell that
  // serves no operation).
  const kept = new Map<
    string,
    { readonly at: number; readonly status: WorkspaceStatus | null }
  >();
  // The workspaces whose last status that could be read named a
  // compatibility number this build does not know. Kept past the status
  // itself: some of what a client does inside a workspace asks no status
  // first, and that is what such a workspace must not be sent while it
  // cannot be asked.
  const tooNew = new Set<string>();

  const isNamingAHigherNumber = (read: WorkspaceStatus | null): boolean =>
    read !== null && read.compatibility > SUPPORTED_WORKSPACE_COMPATIBILITY;

  /** Keep what a status that was answered says, and answer its reading. */
  const keep = (
    workspaceId: string,
    read: WorkspaceStatus | null,
  ): WorkspaceStatusRead => {
    kept.set(workspaceId, { at: now(), status: read });
    // An answer that is no status says nothing of the template, so what was
    // last read of it stands.
    if (isNamingAHigherNumber(read)) tooNew.add(workspaceId);
    else if (read !== null) tooNew.delete(workspaceId);
    return {
      reach: read !== null ? "SERVED" : "NOT_SERVED",
      status: read,
      failureDetail: "",
      isTooNew: tooNew.has(workspaceId),
      isLoginLapsed: false,
    };
  };

  const send = async (
    workspaceId: string,
    method: string,
    path: string,
    body?: JsonObject,
  ): Promise<Answered | Exclude<CarriersOwnAnswer, null>> => {
    const init: RequestInit =
      body === undefined
        ? { method }
        : {
            method,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          };
    try {
      const response = await shellFetcher(workspaceId)(path, init);
      const carrier = await carriersOwnAnswer(response);
      if (carrier !== null) return carrier;
      return { status: response.status, text: await response.text() };
    } catch (error) {
      return error instanceof Error && error.message !== ""
        ? error.message
        : "no answer came";
    }
  };

  const status: WorkspaceRoutes["status"] = async (workspaceId, options) => {
    if (options?.isFresh !== true) {
      const entry = kept.get(workspaceId);
      // An age below zero is a clock that was set back, which says nothing
      // of how long ago the status was read.
      const age = entry === undefined ? -1 : now() - entry.at;
      if (entry !== undefined && age >= 0 && age < WORKSPACE_STATUS_KEPT_MS)
        return {
          reach: entry.status !== null ? "SERVED" : "NOT_SERVED",
          status: entry.status,
          failureDetail: "",
          isTooNew: tooNew.has(workspaceId),
          isLoginLapsed: false,
        };
    }
    const notReached = (
      failureDetail: string,
      isLoginLapsed = false,
    ): WorkspaceStatusRead => ({
      reach: "NOT_REACHED",
      status: null,
      failureDetail,
      isTooNew: tooNew.has(workspaceId),
      isLoginLapsed,
    });
    const answered = await send(workspaceId, "GET", WORKSPACE_STATUS_PATH);
    if (typeof answered === "string") return notReached(answered);
    if (answered === CARRIER_REFUSED_LOGIN)
      return notReached(LOGIN_LAPSED_DETAIL, true);
    if (answered === CARRIER_REFUSED_NEWER_WORKSPACE)
      return keep(workspaceId, STATUS_THIS_BUILD_CANNOT_READ);
    // A shell from before the routes answers a 404, and one from before
    // that answers the workspace's page with a 200. Any other status is a
    // fault of the shell's or of what carried the request, which says
    // nothing of what the workspace serves.
    if (answered.status !== 200 && answered.status !== HTTP_NOT_FOUND)
      return notReached(
        `the workspace answered its status with HTTP ${answered.status}`,
      );
    return keep(
      workspaceId,
      answered.status === 200
        ? statusFromBody(jsonFromText(answered.text))
        : null,
    );
  };

  const forgetStatus = (workspaceId: string): void => {
    kept.delete(workspaceId);
  };

  const pathOf = (
    read: WorkspaceStatusRead,
    operation: WorkspaceOperation,
  ): WorkspaceOperationPath => {
    // Asked before anything else: a workspace that is too new must never be
    // read as one too old to have the route, whether or not it answered its
    // status this time.
    if (read.isTooNew)
      return {
        path: "NEWER_WORKSPACE",
        failureDetail: tooNewSentence,
      };
    if (read.reach === "NOT_REACHED")
      return {
        path: read.isLoginLapsed ? "LOGIN_LAPSED" : "NOT_REACHED",
        failureDetail: read.failureDetail,
      };
    if (read.status === null)
      return { path: "OLDER_TEMPLATE", failureDetail: "" };
    return {
      path: read.status.operations.has(operation) ? "ROUTE" : "OLDER_TEMPLATE",
      failureDetail: "",
    };
  };

  const pathFor: WorkspaceRoutes["pathFor"] = async (workspaceId, operation) =>
    pathOf(await status(workspaceId), operation);

  const call = async <Answer extends object>(
    workspaceId: string,
    request: WorkspaceRouteRequest,
  ): Promise<WorkspaceRouteCall<Answer>> => {
    const read = await status(workspaceId);
    const way = pathOf(read, request.operation);
    if (way.path === "NOT_REACHED" || way.path === "LOGIN_LAPSED")
      return unreached(
        "NOT_REACHED",
        way.failureDetail,
        null,
        way.path === "LOGIN_LAPSED",
      );
    if (way.path === "NEWER_WORKSPACE")
      return unreached("NEWER_WORKSPACE", way.failureDetail);
    if (way.path === "OLDER_TEMPLATE") return unreached("NOT_SERVED");
    const query =
      request.query === undefined || Object.keys(request.query).length === 0
        ? ""
        : `?${new URLSearchParams(request.query).toString()}`;
    const answered = await send(
      workspaceId,
      request.method,
      `${request.path}${query}`,
      request.body,
    );
    if (typeof answered === "string") return unreached("NOT_REACHED", answered);
    if (answered === CARRIER_REFUSED_LOGIN)
      return unreached("NOT_REACHED", LOGIN_LAPSED_DETAIL, null, true);
    if (answered === CARRIER_REFUSED_NEWER_WORKSPACE) {
      // What is kept of the workspace says it is not too new: it is asked afresh.
      forgetStatus(workspaceId);
      return unreached("NEWER_WORKSPACE", tooNewSentence);
    }
    if (answered.status === HTTP_NOT_FOUND) {
      // The workspace named the operation and has no route for it: what is
      // kept of it is stale, and what it is now decides the answer. It may
      // have become too new for this build, which no older path may be
      // taken for, and neither may one be for a workspace that cannot say.
      forgetStatus(workspaceId);
      const fresh = await status(workspaceId);
      if (fresh.isTooNew) return unreached("NEWER_WORKSPACE", tooNewSentence);
      if (fresh.reach === "NOT_REACHED")
        return unreached(
          "NOT_REACHED",
          fresh.failureDetail,
          null,
          fresh.isLoginLapsed,
        );
      if (fresh.status?.operations.has(request.operation) === true)
        return unreached(
          "FAILED",
          `the workspace names ${request.operation} and answered ${request.method} ${request.path} with HTTP ${HTTP_NOT_FOUND}`,
          answered.status,
        );
      return unreached("NOT_SERVED");
    }
    if (answered.status >= 200 && answered.status < 300) {
      const body = jsonFromText(answered.text);
      if (!isPlainObject(body))
        return unreached(
          "FAILED",
          `the workspace answered ${request.method} ${request.path} with something this app cannot read`,
          answered.status,
        );
      return {
        reach: "SERVED",
        answer: body as Answer,
        status: answered.status,
        refusal: null,
        failureDetail: "",
        isLoginLapsed: false,
      };
    }
    if (answered.status >= 400 && answered.status < 500) {
      const parsed = bodyFromText(answered.text);
      const body = isPlainObject(parsed) ? parsed : {};
      return {
        reach: "SERVED",
        answer: null,
        status: answered.status,
        refusal: {
          status: answered.status,
          code: typeof body.code === "string" ? body.code : "",
          detail: detailFromBody(answered.text, answered.status),
          body,
        },
        failureDetail: "",
        isLoginLapsed: false,
      };
    }
    return unreached(
      "FAILED",
      detailFromBody(answered.text, answered.status),
      answered.status,
    );
  };

  return {
    status,
    pathFor,
    call,
    forgetStatus,
    gettingCurrent,
  };
}
