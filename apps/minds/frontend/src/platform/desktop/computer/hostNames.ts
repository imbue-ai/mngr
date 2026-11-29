import type { ComputerHostNames } from "../../computer/hostNames";
import type { DesktopTransport } from "../transport";

export function createDesktopHostNames(
  transport: DesktopTransport,
): ComputerHostNames {
  return {
    availability: (query) => {
      const params = new URLSearchParams({
        name: query.name,
        launch_mode: query.launch_mode,
        account_id: query.account_id,
        cloud_account: query.cloud_account,
      });
      return transport.request(
        `/api/v1/desktop/host-name-available?${params.toString()}`,
        {
          credentials: "same-origin",
          headers: { Accept: "application/json" },
        },
      );
    },
  };
}
