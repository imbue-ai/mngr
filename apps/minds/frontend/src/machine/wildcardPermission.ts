// How the permission that covers a whole scope reads beside the scope's
// others wherever both are switches: while it is held every switch is on,
// and turning one of the others off trades it for the rest.

import { WILDCARD_PERMISSION_NAME } from "./catalogReading";

/** Whether a permission's switch is on: held itself, or covered by the wildcard. */
export function isPermissionSwitchedOn(held: ReadonlySet<string>, permission: string): boolean {
  return held.has(WILDCARD_PERMISSION_NAME) || held.has(permission);
}

/** Whether the wildcard is held over a permission that is not the wildcard
 * itself: turning such a one off cannot be done by taking it away alone. */
export function isCoveredByWildcard(held: ReadonlySet<string>, permission: string): boolean {
  return permission !== WILDCARD_PERMISSION_NAME && held.has(WILDCARD_PERMISSION_NAME);
}

/** What is held once one permission is turned off under the wildcard: every
 * other permission the scope offers, in the order given, and no wildcard. */
export function permissionsLeftWithout(offered: readonly string[], permission: string): string[] {
  return offered.filter((name) => name !== WILDCARD_PERMISSION_NAME && name !== permission);
}
