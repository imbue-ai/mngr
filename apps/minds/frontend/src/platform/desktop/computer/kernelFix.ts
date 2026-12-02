import type { ComputerKernelFix } from "../../computer/kernelFix";
import { JSON_HEADERS, segment } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopKernelFix(
  transport: DesktopTransport,
): ComputerKernelFix {
  return {
    apply: (workspaceId, isForced) =>
      transport.request(`/ui/api/updates/${segment(workspaceId)}/kernel-fix`, {
        method: "POST",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify({ force: isForced }),
      }),
  };
}
