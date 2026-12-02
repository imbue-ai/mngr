import { describe, expect, it } from "vitest";
import { isReconnectNeeded } from "./reconnect";

describe("isReconnectNeeded", () => {
  it("is a 401 the app on this computer answered, marked as its own or not marked at all", () => {
    expect(
      isReconnectNeeded({
        status: 401,
        body: { error: "Not authenticated" },
        answeredBy: "backend",
      }),
    ).toBe(true);
    expect(
      isReconnectNeeded({ status: 401, body: { error: "Not authenticated" } }),
    ).toBe(true);
  });

  it("is not a 401 a pass-through forwarded: that is the upstream refusing the account's session", () => {
    expect(
      isReconnectNeeded({
        status: 401,
        body: { detail: "Invalid token" },
        answeredBy: "upstream",
      }),
    ).toBe(false);
  });

  it("is no other status, whoever answered", () => {
    expect(
      isReconnectNeeded({ status: 403, body: null, answeredBy: "backend" }),
    ).toBe(false);
    expect(
      isReconnectNeeded({ status: 0, body: null, answeredBy: "nobody" }),
    ).toBe(false);
  });
});
