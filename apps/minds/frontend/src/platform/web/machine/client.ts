// The machine client on the web: the groups every platform shares, built
// over the signed path to each workspace's machine
// (specs/web-desktop-consolidation/phase_9_signed_path.md).
//
// The web has no backend to carry out an operation a machine does not name,
// so such an operation is refused (`OPERATION_NOT_SERVED`). It has no browser
// of its own to sign a workspace in to a service with either, so a sign-in
// runs in a sandbox the connector lends, which the page shows
// (`../signin/flow.ts`).

import type { ConnectorAuthSandboxes } from "../../connector/authSandboxes";
import { createMachineBrowserState } from "../../machine/browserState";
import { createChoosingSender } from "../../machine/choosing";
import type { MachineClient } from "../../machine/client";
import { createSharedCredentials } from "../../machine/credentials";
import { doorwayStatusOf } from "../../machine/doorway";
import { createMachinePolicy } from "../../machine/policy";
import { createKeptRequests } from "../../machine/requests";
import { createMachineServices } from "../../machine/services";
import type { MachineCatalog } from "../../machine/operations";
import { createMachineState } from "../../machine/state";
import type { MachineState } from "../../machine/state";
import { createMachineUpdates } from "../../machine/update";
import type { Fetcher } from "../../result";
import { createWebSignIn } from "../signin/flow";
import type { WebSignInDeps } from "../signin/flow";
import type { WorkspaceKeysReader } from "./keys";
import { createWebRequests } from "./requests";
import type { PendingRequestsBook, RequestWorkspace } from "./requests";
import { createWebMachineSender, NOT_SERVED_SENDER } from "./sender";

export interface WebMachineClientDeps {
  /** Reaches the machine origin of a workspace's share gateway. */
  readonly machineFetcher: (workspaceId: string) => Fetcher;
  /** Finds the machine origin of a workspace's share gateway, and throws as
   * the fetcher does for a workspace that has none or is not reached. */
  readonly findMachineOrigin: (workspaceId: string) => Promise<string>;
  readonly keys: WorkspaceKeysReader;
  /** What the tab holds of every machine's pending requests, which the state
   * feed reads into too. */
  readonly book: PendingRequestsBook;
  /** A workspace's name and colour, from its record. */
  readonly workspaceOf: (workspaceId: string) => RequestWorkspace;
  /** The tab's clock, in milliseconds. */
  readonly now?: () => number;
  /** The sandboxes a browser sign-in runs in. */
  readonly sandboxes: ConnectorAuthSandboxes;
  /** What a sign-in takes of the page beside the machine and the sandboxes. */
  readonly signIn: Pick<
    WebSignInDeps,
    | "hostIdOf"
    | "fetchAddress"
    | "timezone"
    | "channel"
    | "schedule"
    | "isVisible"
    | "onVisibilityChange"
    | "callbackStorage"
    | "onCallbackStored"
    | "redraw"
  >;
}

export function createWebMachineClient(
  deps: WebMachineClientDeps,
): MachineClient {
  const signed = createWebMachineSender({
    machineFetcher: deps.machineFetcher,
    findMachineOrigin: deps.findMachineOrigin,
    keys: deps.keys,
    now: deps.now,
  });
  const doorway = {
    status: async (workspaceId: string) =>
      doorwayStatusOf(await signed.status(workspaceId)),
  };
  const sender = createChoosingSender(doorway, signed, NOT_SERVED_SENDER);
  // The catalog each machine last answered: a sign-in takes a service's
  // registration from it, where the page that asks for the sign-in has
  // already read it.
  const heldCatalogs = new Map<string, MachineCatalog>();
  const read = createMachineState(sender);
  const state: MachineState = {
    ...read,
    async catalog(workspaceId) {
      const catalog = await read.catalog(workspaceId);
      if (catalog.ok) heldCatalogs.set(workspaceId, catalog.body);
      return catalog;
    },
  };
  const credentials = createSharedCredentials(sender);
  const browserState = createMachineBrowserState(sender);
  return {
    doorway: { ...doorway, keptStatus: sender.keptStatus },
    state,
    credentials: {
      ...credentials,
      ...createWebSignIn({
        ...deps.signIn,
        sandboxes: deps.sandboxes,
        machine: {
          doorway: { keptStatus: sender.keptStatus },
          state,
          credentials,
          browserState,
        },
        heldCatalog: (workspaceId) => heldCatalogs.get(workspaceId) ?? null,
        now: deps.now,
      }),
    },
    browserState,
    services: createMachineServices(sender),
    policy: createMachinePolicy(sender),
    requests: createWebRequests({
      kept: createKeptRequests(sender),
      book: deps.book,
      workspaceOf: deps.workspaceOf,
    }),
    update: createMachineUpdates(sender, sender),
  };
}
