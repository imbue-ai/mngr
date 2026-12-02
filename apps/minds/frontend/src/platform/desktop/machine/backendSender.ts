// The backend's own answer to each owner operation, for a machine that runs
// no doorway, or whose doorway does not name the operation: a route that
// takes the body the doorway's route of the same path takes and answers the
// same shape.
//
// CLEANUP: delete `createBackendSender`, and the choice
// `machine/choosing.ts` makes between it and the doorway, in phase 14 of
// specs/web-desktop-consolidation/spec.md, once every machine runs a doorway
// that names the operations. `machineRoutePrefix` stays: the routes only the
// desktop has for a machine are under it.

import { operationPath } from "../../machine/operations";
import type { OperationName } from "../../machine/operations";
import { jsonPost } from "../../machine/sender";
import type { OperationSender } from "../../machine/sender";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";

/** The prefix every route the backend answers about one workspace's machine is under. */
export function machineRoutePrefix(workspaceId: string): string {
  return `/ui/api/workspaces/${segment(workspaceId)}/machine`;
}

export function createBackendSender(transport: DesktopTransport): OperationSender {
  const pathOf = (workspaceId: string, operation: OperationName): string =>
    `${machineRoutePrefix(workspaceId)}/${operationPath(operation)}`;
  return {
    read: (workspaceId, operation) =>
      transport.json(pathOf(workspaceId, operation)),
    send: (workspaceId, operation, body, options) =>
      transport.json(pathOf(workspaceId, operation), jsonPost(body, options)),
  };
}
