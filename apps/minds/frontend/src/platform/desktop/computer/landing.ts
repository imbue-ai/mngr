import type { ComputerLanding } from "../../computer/landing";
import type { DesktopTransport } from "../transport";

export function createDesktopLanding(
  transport: DesktopTransport,
): ComputerLanding {
  return {
    extras: (accountId) => {
      const params = new URLSearchParams({ account: accountId });
      return transport.request(
        `/ui/api/create/landing-extras?${params.toString()}`,
        { credentials: "same-origin" },
      );
    },
  };
}
