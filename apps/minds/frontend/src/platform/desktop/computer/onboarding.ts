import type { ComputerOnboarding } from "../../computer/onboarding";
import { JSON_HEADERS } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopOnboarding(
  transport: DesktopTransport,
): ComputerOnboarding {
  return {
    recordConsent: (isReportingAllowed) =>
      transport.request("/ui/api/onboarding/consent", {
        credentials: "same-origin",
        method: "POST",
        headers: JSON_HEADERS,
        body: JSON.stringify({ report_unexpected_errors: isReportingAllowed }),
      }),
    complete: () =>
      transport.request("/ui/api/onboarding/complete", {
        credentials: "same-origin",
        method: "POST",
      }),
    signinLanding: (accountId) =>
      transport.request(
        `/ui/api/onboarding/signin-landing?account=${encodeURIComponent(accountId)}`,
        { credentials: "same-origin" },
      ),
  };
}
