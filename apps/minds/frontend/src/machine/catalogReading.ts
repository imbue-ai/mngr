// A machine's catalog as the pages read it: one record for each scope a
// service exposes, with the permission that covers the whole scope offered
// first and the handshakes set aside.

import type {
  CatalogService,
  MachineCatalog,
  MachineSnapshot,
} from "../platform/machine/operations";

/** The permission that covers a whole scope. The catalog never lists it:
 * every scope admits it, and a page offers it as a choice of its own. */
export const WILDCARD_PERMISSION_NAME = "any";

export interface ScopeInfo {
  serviceName: string;
  scope: string;
  displayName: string;
  /** What can be granted: the wildcard first, then the catalog's choices in its order. */
  permissionSchemas: string[];
  /** What every grant under the scope carries without being chosen. */
  implicitPermissionSchemas: string[];
  descriptionByPermissionName: ReadonlyMap<string, string>;
}

export function scopeInfosOf(service: CatalogService): ScopeInfo[] {
  return service.scopes.map((scope) => ({
    serviceName: service.name,
    scope: scope.scope,
    displayName: scope.display_name,
    permissionSchemas: [
      WILDCARD_PERMISSION_NAME,
      ...scope.permissions
        .filter(
          (permission) =>
            permission.name !== WILDCARD_PERMISSION_NAME &&
            !permission.is_implicit,
        )
        .map((permission) => permission.name),
    ],
    implicitPermissionSchemas: scope.permissions
      .filter((permission) => permission.is_implicit)
      .map((permission) => permission.name),
    descriptionByPermissionName: new Map(
      scope.permissions
        .filter((permission) => (permission.description ?? "") !== "")
        .map((permission) => [permission.name, permission.description ?? ""]),
    ),
  }));
}

/** The service of the catalog that exposes `scope`, with that scope's record. */
export function findScope(
  catalog: MachineCatalog,
  scope: string,
): { service: CatalogService; info: ScopeInfo } | null {
  for (const service of catalog.services) {
    const info = scopeInfosOf(service).find((entry) => entry.scope === scope);
    if (info !== undefined) return { service, info };
  }
  return null;
}

export function findService(
  catalog: MachineCatalog,
  serviceName: string,
): CatalogService | null {
  return (
    catalog.services.find((service) => service.name === serviceName) ?? null
  );
}

/** Whether a service is one a latchkey plugin adds: it rides an API the
 * service does not document, and can stop working without notice. */
export function isExperimentalService(service: CatalogService): boolean {
  return service.kind === "PLUGIN";
}

/** The accounts the machine stores for one service, as the snapshot lists them. */
export function storedAccountsOf(
  snapshot: MachineSnapshot,
  serviceName: string,
): string[] {
  return snapshot.accounts
    .filter((entry) => entry.service === serviceName)
    .map((entry) => entry.account);
}

/** What one account holds within one scope, from every grant the snapshot lists for the pair. */
export function grantedPermissionsOf(
  snapshot: MachineSnapshot,
  scope: string,
  account: string,
): Set<string> {
  const granted = new Set<string>();
  for (const grant of snapshot.grants) {
    if (grant.scope !== scope || grant.account !== account) continue;
    for (const permission of grant.permissions) granted.add(permission);
  }
  return granted;
}

/** How many more requests each permission is allowed for by the grants that
 * hold for a number of requests, for one account within one scope. A
 * permission several such grants name is allowed for the sum of them. */
export function limitedUsesLeftOf(
  snapshot: MachineSnapshot,
  scope: string,
  account: string,
): Map<string, number> {
  const usesLeft = new Map<string, number>();
  for (const grant of snapshot.limited_grants ?? []) {
    if (grant.scope !== scope || grant.account !== account) continue;
    for (const permission of grant.permissions)
      usesLeft.set(permission, (usesLeft.get(permission) ?? 0) + grant.remaining_uses);
  }
  return usesLeft;
}

/** Where a service's requests leave from: its route, or the machine itself
 * when the snapshot names none. */
export function routeOf(snapshot: MachineSnapshot, serviceName: string): string[] {
  const route = snapshot.routes.find((entry) => entry.service === serviceName);
  return route === undefined ? ["self"] : [...route.route];
}
