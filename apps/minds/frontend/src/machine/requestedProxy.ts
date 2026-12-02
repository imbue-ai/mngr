// A permission request's ask for a proxy: for the service's requests to leave
// through the computer that approves it. That is no permission, so the dialog
// offers it as a switch, on because the agent asked, and an approval with the
// switch left on puts this computer first on the service's route. A service
// whose route already names this computer gets no switch: there is nothing to
// decide.

import type { MachineSnapshot } from "../platform/machine/operations";
import { SELF_HOP } from "../models/desktopEgressRoute";
import { routeOf } from "./catalogReading";
import { describeWhyDesktopEgressIsUnsupported, listWorkspaceDesktops } from "./desktopEgress";
import type { ThisComputer } from "./thisComputer";
import type { RequestedProxy } from "./views";

/** What the dialog draws the proxy switch from, or null when it draws none:
 * the agent asked for no proxy, no route through a desktop can be set for
 * the workspace, or the service's route already names this computer. */
export function buildRequestedProxy(
  isProxyRequested: boolean,
  serviceName: string,
  snapshot: MachineSnapshot,
  computer: ThisComputer,
): RequestedProxy | null {
  if (!isProxyRequested) return null;
  if (describeWhyDesktopEgressIsUnsupported(computer, snapshot) !== null) return null;
  const route = routeOf(snapshot, serviceName);
  if (route.includes(computer.deviceId)) return null;
  return {
    resulting_route: [computer.deviceId, ...route],
    desktops: listWorkspaceDesktops(computer.deviceId, new Map([[serviceName, route]])),
  };
}

/** What an approval does about the service's route. */
export type ProxyDecision =
  | { kind: "NOT_ASKED" }
  /** This computer is to be first on the route. `route` is the one to set,
   * or null when the route already names this computer and stays as it is. */
  | { kind: "PUT_FIRST"; route: string[] | null; currentRoute: string[] }
  /** Nothing is set, and the agent is told why. */
  | { kind: "NOT_SET_UP"; reason: string }
  /** The switch was left on for a workspace that can no longer have a
   * proxy: the approval stops, and the user turns the switch off. */
  | { kind: "NO_LONGER_SUPPORTED"; reason: string };

/** What the agent is told became of its proxy when the client that approved
 * has no computer of the user's behind it. The proxy can be set up from one
 * that has, so the agent may ask again once the user says they are at one. */
const NO_COMPUTER_REASON =
  "the client the user approved from has no computer to send requests through. The user can set it up by " +
  "approving from Imbue Studio on a computer, so ask again only if they say they are at one.";

/** Turn the dialog's switch into what the approval does about the route.
 * `isSwitchDrawn` says the dialog offered the switch, and `isSwitchOn` where
 * the user left it. `snapshot` is the machine as it stands when the route is
 * about to be set. `hasComputer` says the client is on a computer of the
 * user's, which is what a route would name. */
export function decideProxy(
  isProxyRequested: boolean,
  isSwitchDrawn: boolean,
  isSwitchOn: boolean,
  serviceName: string,
  snapshot: MachineSnapshot,
  computer: ThisComputer,
  hasComputer: boolean,
): ProxyDecision {
  if (!isProxyRequested) return { kind: "NOT_ASKED" };
  if (isSwitchDrawn && !isSwitchOn) return { kind: "NOT_SET_UP", reason: "the user turned it off." };
  if (!hasComputer) return { kind: "NOT_SET_UP", reason: NO_COMPUTER_REASON };
  const unsupportedReason = describeWhyDesktopEgressIsUnsupported(computer, snapshot);
  if (unsupportedReason !== null)
    return { kind: isSwitchDrawn ? "NO_LONGER_SUPPORTED" : "NOT_SET_UP", reason: unsupportedReason };
  const currentRoute = routeOf(snapshot, serviceName);
  if (currentRoute.includes(computer.deviceId)) return { kind: "PUT_FIRST", route: null, currentRoute };
  if (!isSwitchDrawn)
    // The user was never asked whether the service's requests may leave through this computer.
    return { kind: "NOT_SET_UP", reason: "the approval dialog could not offer it. Ask again to set it up." };
  return { kind: "PUT_FIRST", route: [computer.deviceId, ...currentRoute], currentRoute };
}

/** A route spelled out for the agent, naming desktops by the ids it knows them by. */
export function describeRouteForAgent(route: readonly string[]): string {
  return route.map((hop) => (hop === SELF_HOP ? "your machine itself" : `the desktop ${hop}`)).join(", then ");
}

/** The sentence added to the agent's notice of a grant, for what became of
 * the proxy it asked for; "" when it asked for none. */
export function proxyNoteFor(decision: ProxyDecision, serviceLabel: string): string {
  switch (decision.kind) {
    case "NOT_ASKED":
    case "NO_LONGER_SUPPORTED":
      return "";
    case "NOT_SET_UP":
      return ` The proxy you asked for was not set up: ${decision.reason}`;
    case "PUT_FIRST":
      if (decision.route !== null)
        return ` Requests to ${serviceLabel} now leave from ${describeRouteForAgent(decision.route)}.`;
      return (
        ` Requests to ${serviceLabel} already leave from ${describeRouteForAgent(decision.currentRoute)}, ` +
        "so the proxy you asked for changed nothing."
      );
  }
}
