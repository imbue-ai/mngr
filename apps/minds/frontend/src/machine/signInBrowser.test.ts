import { describe, expect, it } from "vitest";
import { catalogService } from "../platform/machine/fixtures.testing";
import type { CatalogService } from "../platform/machine/operations";
import { signInBrowserFor } from "./signInBrowser";
import type { SignInBrowserQuestion } from "./signInBrowser";

/** A service whose catalog entry says its sign-in runs in a system browser, or not. */
function service(name: string, isSystemBrowserSupported: boolean): CatalogService {
  return catalogService({
    name,
    sign_in: {
      is_browser_supported: true,
      is_system_browser_supported: isSystemBrowserSupported,
      credential_fields: [],
    },
  });
}

/** A sign-in that every condition holds for. */
const OWN_BROWSER_SIGN_IN: SignInBrowserQuestion = {
  offeredBrowsers: ["SANDBOX", "OWN"],
  service: service("notion-mcp", true),
  isNewAccount: false,
  method: null,
};

describe("signInBrowserFor", () => {
  it("is the owner's own browser when every condition holds", () => {
    expect(signInBrowserFor(OWN_BROWSER_SIGN_IN)).toBe("OWN");
  });

  it.each<[string, Partial<SignInBrowserQuestion>]>([
    ["the sandbox offers its own browser alone", { offeredBrowsers: ["SANDBOX"] }],
    ["the sandbox is from before it said what it offers", { offeredBrowsers: [] }],
    ["the catalog does not say the sign-in runs in a system browser", { service: service("slack", false) }],
    ["the sign-in is of another account of a service that has one", { isNewAccount: true }],
    ["the service is on the exclusion list", { service: service("ramp", true) }],
    ["the service is a Google one, whose client redirects to loopback alone", { service: service("google-gmail", true) }],
    ["the sign-in is by a method", { method: "APP" }],
  ])("is the sandbox's browser when %s", (_condition, change) => {
    expect(signInBrowserFor({ ...OWN_BROWSER_SIGN_IN, ...change })).toBe("SANDBOX");
  });
});
