import { createMachineBrowserState } from "../../machine/browserState";
import { createChoosingSender } from "../../machine/choosing";
import type { MachineClient } from "../../machine/client";
import { createSharedCredentials } from "../../machine/credentials";
import { createMachineDoorway } from "../../machine/doorway";
import { createMachinePolicy } from "../../machine/policy";
import { createKeptRequests } from "../../machine/requests";
import { createDoorwaySender } from "../../machine/sender";
import type { MachineDoorwayFetcher } from "../../machine/sender";
import { createMachineServices } from "../../machine/services";
import { createMachineState } from "../../machine/state";
import { createMachineUpdates } from "../../machine/update";
import { machineDoorwayFetcher } from "../transport";
import type { DesktopTransport } from "../transport";
import { createBackendSender } from "./backendSender";
import { createDesktopSignIn } from "./credentials";
import { createDesktopRequests } from "./requests";

export function createDesktopMachineClient(
  transport: DesktopTransport,
): MachineClient {
  const doorwayFetcher: MachineDoorwayFetcher = (workspaceId) =>
    machineDoorwayFetcher(transport.raw, workspaceId);
  const doorway = createMachineDoorway(doorwayFetcher);
  const viaDoorway = createDoorwaySender(doorwayFetcher);
  const sender = createChoosingSender(
    doorway,
    viaDoorway,
    createBackendSender(transport),
  );
  return {
    doorway: { ...doorway, keptStatus: sender.keptStatus },
    state: createMachineState(sender),
    credentials: {
      ...createSharedCredentials(sender),
      ...createDesktopSignIn(transport),
    },
    browserState: createMachineBrowserState(sender),
    services: createMachineServices(sender),
    policy: createMachinePolicy(sender),
    requests: {
      ...createDesktopRequests(transport),
      ...createKeptRequests(viaDoorway),
    },
    update: createMachineUpdates(viaDoorway, sender),
  };
}
