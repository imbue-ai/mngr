import { DoorwayError } from '../errors.js';
import {
  grantablePermissionNames,
  implicitPermissionNames,
  withImplicitPermissions,
  type ServiceScope,
} from './servicesCatalog.js';

/** A permission is not one a client can turn on or off under a scope. */
export class PermissionNotGrantableError extends DoorwayError {}

/**
 * The whole set of permissions one account holds for a scope once one of
 * them was turned on or off. It is the set, and never a difference: the
 * catalog's permissions in the catalog's order with the turned one added or
 * taken away, then any the account holds that the catalog does not know,
 * which are kept as they are, then the scope's implicit ones whenever
 * anything else is left. So a rule from before a handshake was implied gains
 * it at its first turn, and the set empties once the last chosen one goes.
 */
export function computeConnectorPermissions(
  scope: ServiceScope,
  current: readonly string[],
  permission: string,
  isEnabled: boolean
): readonly string[] {
  const grantable = grantablePermissionNames(scope);
  if (!grantable.includes(permission)) {
    throw new PermissionNotGrantableError(
      `The permission ${permission} cannot be granted under the scope ${scope.scope}.`
    );
  }
  const implicit = implicitPermissionNames(scope);
  const membership = new Set(current.filter((name) => !implicit.includes(name)));
  if (isEnabled) {
    membership.add(permission);
  } else {
    membership.delete(permission);
  }
  const known = grantable.filter((name) => membership.has(name));
  const unknown = current.filter((name) => !grantable.includes(name) && membership.has(name));
  return withImplicitPermissions(scope, [...known, ...unknown]);
}
