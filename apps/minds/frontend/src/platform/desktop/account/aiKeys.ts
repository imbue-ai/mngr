import type { AccountAiKeys } from "../../account/aiKeys";
import type { DesktopTransport } from "../transport";

export function createDesktopAiKeys(
  transport: DesktopTransport,
): AccountAiKeys {
  return {
    context: (workspace) =>
      transport.request(
        `/ui/api/ai-keys?workspace=${encodeURIComponent(workspace)}`,
        { credentials: "same-origin" },
      ),
  };
}
