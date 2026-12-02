import type { AccountWebLogin } from "../../account/webLogin";
import { segment } from "../paths";
import { requestKeepingNoAnswerReason } from "../requests";
import type { DesktopTransport } from "../transport";

export function createDesktopWebLogin(
  transport: DesktopTransport,
): AccountWebLogin {
  return {
    start: () =>
      requestKeepingNoAnswerReason(transport, "/auth/api/web-login/start", {
        method: "POST",
        credentials: "same-origin",
      }),
    status: (flowId) =>
      transport.request(`/auth/api/web-login/status/${segment(flowId)}`, {
        credentials: "same-origin",
      }),
  };
}
