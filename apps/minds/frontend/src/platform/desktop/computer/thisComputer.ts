import type { ComputerThisComputer } from "../../computer/thisComputer";
import type { DesktopTransport } from "../transport";

export function createDesktopThisComputer(
  transport: DesktopTransport,
): ComputerThisComputer {
  return {
    get: () => transport.json("/ui/api/this-computer"),
  };
}
