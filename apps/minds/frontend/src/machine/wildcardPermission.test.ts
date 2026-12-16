import { describe, expect, it } from "vitest";
import { isCoveredByWildcard, isPermissionSwitchedOn, permissionsLeftWithout } from "./wildcardPermission";

describe("isPermissionSwitchedOn", () => {
  it.each([
    [["slack-chat-read"], "slack-chat-read", true],
    [["slack-chat-read"], "slack-chat-write", false],
    [["any"], "slack-chat-write", true],
    [["any"], "any", true],
    [["slack-chat-read"], "any", false],
  ])("reads the switch of %j held, for %s, as on: %j", (held, permission, expected) => {
    expect(isPermissionSwitchedOn(new Set(held), permission)).toBe(expected);
  });
});

describe("isCoveredByWildcard", () => {
  it.each([
    [["any"], "slack-chat-read", true],
    [["any", "slack-chat-read"], "slack-chat-read", true],
    [["any"], "any", false],
    [["slack-chat-read"], "slack-chat-read", false],
  ])("says of %j held whether the wildcard covers %s: %j", (held, permission, expected) => {
    expect(isCoveredByWildcard(new Set(held), permission)).toBe(expected);
  });
});

describe("permissionsLeftWithout", () => {
  it("leaves every other permission in the order offered, and no wildcard", () => {
    expect(permissionsLeftWithout(["any", "slack-read-all", "slack-chat-read", "slack-chat-write"], "slack-chat-read")).toEqual([
      "slack-read-all",
      "slack-chat-write",
    ]);
  });

  it("leaves nothing of a scope that offers one permission besides the wildcard", () => {
    expect(permissionsLeftWithout(["any", "strava-read"], "strava-read")).toEqual([]);
  });
});
