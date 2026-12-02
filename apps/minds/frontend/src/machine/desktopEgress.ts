// Whether a service's requests can be sent out through the user's computers,
// and which computers a route can name. The route as a switch, and editing
// one, is `models/desktopEgressRoute.ts`.

import type { MachineSnapshot } from "../platform/machine/operations";
import { desktopEgressMode, SELF_HOP } from "../models/desktopEgressRoute";
import { compareText } from "./accounts";
import type { ThisComputer } from "./thisComputer";
import type { DesktopEgressSetting, WorkspaceDesktop } from "./views";

/** Why no route but the machine itself can be set for a workspace's
 * services, or null when one can. */
export function describeWhyDesktopEgressIsUnsupported(computer: ThisComputer, snapshot: MachineSnapshot): string | null {
  if (computer.deviceId === "")
    return "Imbue Studio does not know this computer's device id, so it cannot send requests through this computer.";
  // A workspace whose credentials live in this computer's store runs here, or on a machine this computer did not set up.
  if (snapshot.is_store_shared)
    return (
      "This workspace does not run on a machine of its own that Imbue Studio has set up from this computer, " +
      "so its requests cannot be sent through this computer."
    );
  return null;
}

export function buildDesktopEgressSetting(
  computer: ThisComputer,
  snapshot: MachineSnapshot,
  route: readonly string[],
): DesktopEgressSetting {
  if (describeWhyDesktopEgressIsUnsupported(computer, snapshot) !== null)
    return { is_supported: false, mode: "OFF", route: [SELF_HOP] };
  return { is_supported: true, mode: desktopEgressMode(route, computer.deviceId), route: [...route] };
}

/** The desktops a route can name: this computer, then the others some route
 * already names. The app has no list of the user's computers, so another one
 * can be offered only once a route names it. */
export function listWorkspaceDesktops(
  deviceId: string,
  routeByServiceName: ReadonlyMap<string, readonly string[]>,
): WorkspaceDesktop[] {
  const others = new Set<string>();
  for (const serviceName of [...routeByServiceName.keys()].sort(compareText)) {
    for (const hop of routeByServiceName.get(serviceName) ?? []) {
      if (hop !== SELF_HOP && hop !== deviceId) others.add(hop);
    }
  }
  const thisComputer: WorkspaceDesktop[] = deviceId === "" ? [] : [{ device_id: deviceId, is_this_computer: true }];
  return [...thisComputer, ...[...others].map((hop) => ({ device_id: hop, is_this_computer: false }))];
}

export function routesByServiceName(snapshot: MachineSnapshot): Map<string, readonly string[]> {
  return new Map(snapshot.routes.map((entry) => [entry.service, entry.route]));
}
