// What the address a page was opened at asks of the home page, once its list
// of workspaces has been read. The download page's links to Studio in the
// browser (apps/remote_service_connector/frontend/src/journey/DesktopDownload.ts)
// ask for a workspace to be created, which only an account with no workspace
// of its own gets: its first workspace is started at once, as the desktop's
// first run starts it, and the creating page follows it. The ask is taken out
// of the address before anything is sent, so Back, a reload or a later empty
// home page never answers it again.

import type { CreateSubmitResult } from "./create";

/** The query parameter the ask rides in. */
export const ARRIVAL_PARAMETER = "arrive";

/** The one ask there is: a first workspace, for an account with nothing to go back to. */
export const ARRIVE_AT_CREATE = "create";

/** What the home page knows of the account's workspaces when it answers the ask. */
export interface ArrivalFacts {
  /** Whether the list has been read at all (`WorkspacesStore.isLoaded`). */
  readonly isListLoaded: boolean;
  /** Whether anything listed is or was a workspace of the account's own; on a computer, one of any of its accounts
   * counts too. */
  readonly hasOwnWorkspaces: boolean;
  /** Whether the list may still grow without anyone creating anything: a
   * computer still discovering what it runs. */
  readonly isDiscovering: boolean;
}

/**
 * What the home page does with the address's ask:
 * - `NOT_ASKED`: the address asks nothing this build knows, and is left as it is.
 * - `WAIT`: the list cannot answer yet.
 * - `STAY_HOME`: the account has a workspace; the ask is taken out of the address.
 * - `START_FIRST_WORKSPACE`: the account has none; the ask is taken out and its first workspace's create sent.
 */
export type ArrivalVerdict = "NOT_ASKED" | "WAIT" | "STAY_HOME" | "START_FIRST_WORKSPACE";

export function arrivalVerdict(
  ask: string | null,
  facts: ArrivalFacts,
): ArrivalVerdict {
  if (ask !== ARRIVE_AT_CREATE) return "NOT_ASKED";
  if (!facts.isListLoaded) return "WAIT";
  if (facts.hasOwnWorkspaces) return "STAY_HOME";
  return facts.isDiscovering ? "WAIT" : "START_FIRST_WORKSPACE";
}

/**
 * Where the home page goes once the first workspace's create has answered:
 * - `FOLLOW_CREATE`: it was accepted, and the creating page follows it.
 * - `OPEN_FORM`: it was refused; the form shows why when the person presses Create.
 * - `STAY_HOME`: it got no answer, or an acceptance that names nothing to
 *   follow. It may have been taken, and a second create would make a second
 *   workspace, so the home page's list shows the workspace if there is one.
 */
export type FirstWorkspaceStart =
  | { readonly kind: "FOLLOW_CREATE"; readonly operationId: string }
  | { readonly kind: "OPEN_FORM" }
  | { readonly kind: "STAY_HOME" };

const HTTP_ACCEPTED = 202;
const FIRST_REFUSAL_STATUS = 400;

export function firstWorkspaceStartOf(result: CreateSubmitResult): FirstWorkspaceStart {
  const operationId = result.data.operation_id;
  if (result.status === HTTP_ACCEPTED && typeof operationId === "string")
    return { kind: "FOLLOW_CREATE", operationId };
  return result.status >= FIRST_REFUSAL_STATUS ? { kind: "OPEN_FORM" } : { kind: "STAY_HOME" };
}

/** `route` (a path and its query, as `m.route.get()` answers it) without the
 * ask, every other parameter left exactly as it was written. */
export function routeWithoutArrival(route: string): string {
  // Cut as Mithril's parsePathname reads a route: the query runs from the
  // first "?" to the first "#".
  const hashIndex = route.indexOf("#");
  const fragment = hashIndex < 0 ? "" : route.slice(hashIndex);
  const pathAndQuery = hashIndex < 0 ? route : route.slice(0, hashIndex);
  const queryIndex = pathAndQuery.indexOf("?");
  if (queryIndex < 0) return route;
  const path = pathAndQuery.slice(0, queryIndex);
  const kept = pathAndQuery
    .slice(queryIndex + 1)
    .split("&")
    .filter((pair) => pair !== "" && parameterName(pair) !== ARRIVAL_PARAMETER);
  return (kept.length === 0 ? path : `${path}?${kept.join("&")}`) + fragment;
}

/** The decoded name of a `name=value` pair; a name that does not decode is read as written. */
function parameterName(pair: string): string {
  const name = pair.split("=")[0];
  try {
    return decodeURIComponent(name);
  } catch {
    return name;
  }
}
