// How the desktop's front end reaches its own backend: the one place that
// calls the global `fetch` and opens an `EventSource`.
//
// Every entry point reads the global when it is called, not when the
// transport is built, so a test that replaces the global still sees the
// request.

import { requestJson } from "../result";
import type { Fetcher, JsonRequester, RequestResult } from "../result";
import type { EventSourceLike } from "../streams";

/** The header a pass-through requires: a page of another origin cannot add a
 * header of its own without a preflight, which the backend never answers. */
export const PASSTHROUGH_HEADER = "X-Imbue-Studio-Passthrough";

const CONNECTOR_PASSTHROUGH_PREFIX = "/ui/api/passthrough/connector";
const WORKSPACE_PASSTHROUGH_PREFIX = "/ui/api/passthrough/workspace";
const MACHINE_PASSTHROUGH_PREFIX = "/ui/api/passthrough/machine";

export interface DesktopTransport {
  /** The request exactly as given, read into a result. */
  readonly request: JsonRequester;
  /** The request with the window's session named beneath the caller's init,
   * read into a result. A request that got no response answers a sentence
   * under `error`. */
  readonly json: JsonRequester;
  /** The response itself, for the few answers that are not read as JSON. */
  readonly raw: Fetcher;
  openEventSource(path: string): EventSourceLike;
}

function globalFetcher(): Fetcher {
  return (path, init) =>
    // No init is passed on when none was given, so the global is called
    // exactly as the transport was.
    init === undefined ? fetch(path) : fetch(path, init);
}

/** The transport of the running app. */
export function browserDesktopTransport(): DesktopTransport {
  return desktopTransportOverFetch(
    globalFetcher(),
    (path) => new EventSource(path) as unknown as EventSourceLike,
  );
}

/** A transport whose every request goes through `fetcher`. */
export function desktopTransportOverFetch(
  fetcher: Fetcher,
  openEventSource: (path: string) => EventSourceLike = noEventSource,
): DesktopTransport {
  return {
    request: (path, init) => requestJson(fetcher, path, init),
    raw: fetcher,
    json: async (path, init) =>
      withNoAnswerSentence(
        await requestJson(fetcher, path, {
          credentials: "same-origin",
          ...init,
        }),
      ),
    openEventSource,
  };
}

/** A transport for a test whose fake answers results, not responses. */
export function desktopTransportOverJson(
  json: JsonRequester,
  openEventSource: (path: string) => EventSourceLike = noEventSource,
): DesktopTransport {
  return { request: json, json, raw: noRawFetch, openEventSource };
}

/** A request that got no response, given a body with a sentence under
 * `error`: the models that read a `json` result show that sentence. */
function withNoAnswerSentence(result: RequestResult): RequestResult {
  if (result.ok || result.status !== 0) return result;
  return { ...result, body: { error: "Could not reach the app server." } };
}

export function noRawFetch(): Promise<Response> {
  throw new Error("This transport answers results only; it has no raw fetch.");
}

export function noEventSource(): EventSourceLike {
  throw new Error("This transport opens no event source.");
}

function withPassthroughHeader(init: RequestInit | undefined): RequestInit {
  const headers = new Headers(init?.headers);
  headers.set(PASSTHROUGH_HEADER, "1");
  return { credentials: "same-origin", ...init, headers };
}

/** The connector, for one account: its paths travel under the connector
 * pass-through, which adds the account's token. */
export function connectorFetcher(raw: Fetcher, accountId: string): Fetcher {
  const prefix = `${CONNECTOR_PASSTHROUGH_PREFIX}/${encodeURIComponent(accountId)}`;
  return (path, init) => raw(`${prefix}${path}`, withPassthroughHeader(init));
}

/** One service of one workspace: its paths travel under the workspace
 * pass-through, over the local forward. */
export function workspaceServiceFetcher(
  raw: Fetcher,
  workspaceId: string,
  serviceName: string,
): Fetcher {
  const prefix = `${WORKSPACE_PASSTHROUGH_PREFIX}/${encodeURIComponent(workspaceId)}/${encodeURIComponent(serviceName)}`;
  return (path, init) => raw(`${prefix}${path}`, withPassthroughHeader(init));
}

/** The owner side of the doorway of one workspace's machine: its paths travel
 * under the machine pass-through, which reaches this computer's doorway or the
 * machine's own. */
export function machineDoorwayFetcher(
  raw: Fetcher,
  workspaceId: string,
): Fetcher {
  const prefix = `${MACHINE_PASSTHROUGH_PREFIX}/${encodeURIComponent(workspaceId)}`;
  return (path, init) => raw(`${prefix}${path}`, withPassthroughHeader(init));
}
