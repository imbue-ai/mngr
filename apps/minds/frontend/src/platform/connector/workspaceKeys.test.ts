import { describe, expect, it } from "vitest";
import type { RequestOutcome } from "../result";
import { isUnknownWorkspaceRefusal } from "./workspaceKeys";

const UNKNOWN_WORKSPACE = "No active workspace record for this workspace";

describe("isUnknownWorkspaceRefusal", () => {
  it("is the connector's 403 that says it holds no active record of the workspace", () => {
    expect(
      isUnknownWorkspaceRefusal({
        status: 403,
        body: { detail: UNKNOWN_WORKSPACE },
        answeredBy: "upstream",
      }),
    ).toBe(true);
  });

  it.each<{ name: string; outcome: RequestOutcome }>([
    {
      name: "another 403 of the connector's",
      outcome: {
        status: 403,
        body: { detail: "Workspace does not belong to this account" },
        answeredBy: "upstream",
      },
    },
    {
      name: "a structured 403",
      outcome: {
        status: 403,
        body: { detail: { code: "quota_exceeded", message: UNKNOWN_WORKSPACE } },
        answeredBy: "upstream",
      },
    },
    {
      name: "the same sentence on another status",
      outcome: {
        status: 404,
        body: { detail: UNKNOWN_WORKSPACE },
        answeredBy: "upstream",
      },
    },
    {
      name: "the same sentence from the local backend",
      outcome: {
        status: 403,
        body: { detail: UNKNOWN_WORKSPACE },
        answeredBy: "backend",
      },
    },
    {
      name: "a 403 with no body",
      outcome: { status: 403, body: null, answeredBy: "upstream" },
    },
  ])("is not $name", ({ outcome }) => {
    expect(isUnknownWorkspaceRefusal(outcome)).toBe(false);
  });
});
