// How the web's front end reaches the connector: from a page the connector
// itself serves, so every request is to the page's own origin and carries the
// browser session's cookies.
//
// The readers of a failed connector call (`connector/failure.ts`) were
// written for the desktop, where a request travels through a pass-through of
// the local backend that marks every answer it forwards. Here nothing stands
// between the page and the connector, so every answer that arrives is the
// connector's own and is given the same mark: a failure then reads as it
// does on the desktop, and a request nothing answered still reads as nobody's.

import { connectorFailureOf } from "../connector/failure";
import { UPSTREAM_MARK_HEADER } from "../result";
import type { Fetcher, JsonObject } from "../result";
import { builtDeployId } from "./deploy";

/** The header by which a client names itself to the connector, which records
 * it in its access log: a browser does not let a page set `User-Agent`. */
export const CLIENT_HEADER = "X-Imbue-Client";

const SESSION_REFRESH_PATH = "/accounts/auth/session/refresh";
const HTTP_UNAUTHORIZED = 401;
const HTTP_CONFLICT = 409;
// The connector's refusal of a browser session whose account has a desktop
// to update before the web is open to it (`DESKTOP_UPDATE_REQUIRED_CODE` in
// its client_sightings.py).
const DESKTOP_UPDATE_REQUIRED_CODE = "desktop_update_required";

export interface WebConnectorFetcherOptions {
  /** How the page reaches its own origin. The running app's is the global
   * `fetch`, read when a request is sent so that a test's replacement is used. */
  readonly fetch?: Fetcher;
  /** The deploy this page was built for, which the client header names. */
  readonly deployId?: string;
  /** Called each time the connector stands by a 401 after it was asked to
   * renew the session: the account is signed out of this browser. */
  readonly onSessionGone?: () => void;
  /** Called each time the connector refuses a request because the account
   * has a desktop to update before the web is open to it: the gate that let
   * this page open no longer would. */
  readonly onDesktopUpdateRequired?: () => void;
}

function globalFetcher(): Fetcher {
  return (path, init) => fetch(path, init);
}

/** The statuses whose answer has no body by definition. A browser hands such
 * an answer an empty body all the same, and a new response of one of these
 * statuses refuses to be made over any body at all. */
const BODILESS_STATUSES: ReadonlySet<number> = new Set([204, 205, 304]);

/** `response` as the connector's own answer. A response cannot be given a
 * header once it has arrived, so it is handed on as a new one over the same
 * body. */
function asConnectorsAnswer(response: Response): Response {
  const headers = new Headers(response.headers);
  headers.set(UPSTREAM_MARK_HEADER, "1");
  const body = BODILESS_STATUSES.has(response.status) ? null : response.body;
  return new Response(body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

/** Whether an answer is the connector's refusal for a desktop that has to
 * update. The answer is read from a copy, so its body is left for the caller. */
async function isDesktopUpdateRequired(response: Response): Promise<boolean> {
  if (response.status !== HTTP_CONFLICT) return false;
  const body: unknown = await response
    .clone()
    .json()
    .catch(() => null);
  if (body === null || typeof body !== "object" || Array.isArray(body))
    return false;
  const failure = connectorFailureOf({
    status: response.status,
    body: body as JsonObject,
    answeredBy: "upstream",
  });
  return failure.code === DESKTOP_UPDATE_REQUIRED_CODE;
}

/** A fetcher for the connector that served the page. A request the connector
 * answers 401 has the session renewed once and is then sent once more; a
 * connector that refuses to renew it leaves the 401 as the answer. */
export function createWebConnectorFetcher(
  options: WebConnectorFetcherOptions = {},
): Fetcher {
  const send = options.fetch ?? globalFetcher();
  const clientName = `web/${options.deployId ?? builtDeployId()}`;
  // Every request that meets a lapsed session waits on one renewal: the
  // connector reads a second use of the same refresh token as a stolen one.
  let renewal: Promise<Response> | null = null;

  function sendAsClient(path: string, init?: RequestInit): Promise<Response> {
    const headers = new Headers(init?.headers);
    headers.set(CLIENT_HEADER, clientName);
    return send(path, { credentials: "same-origin", ...init, headers });
  }

  function renewSession(): Promise<Response> {
    renewal ??= sendAsClient(SESSION_REFRESH_PATH, { method: "POST" }).finally(
      () => {
        renewal = null;
      },
    );
    return renewal;
  }

  async function answered(response: Response): Promise<Response> {
    if (await isDesktopUpdateRequired(response))
      options.onDesktopUpdateRequired?.();
    return asConnectorsAnswer(response);
  }

  return async (path, init) => {
    const first = await sendAsClient(path, init);
    if (first.status !== HTTP_UNAUTHORIZED) return answered(first);
    const renewed = await renewSession();
    if (renewed.ok) return answered(await sendAsClient(path, init));
    if (renewed.status === HTTP_UNAUTHORIZED) {
      options.onSessionGone?.();
      return asConnectorsAnswer(first);
    }
    // A renewal that failed some other way gave no verdict on the session, so
    // its failure is the answer and the 401 is not: a caller that reads a 401
    // as a sign-out must not be handed one the connector did not stand by.
    return asConnectorsAnswer(
      new Response(await renewed.clone().text(), {
        status: renewed.status,
        statusText: renewed.statusText,
        headers: renewed.headers,
      }),
    );
  };
}
