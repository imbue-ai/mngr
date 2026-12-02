import { describe, expect, it } from "vitest";
import { forwardedResponse } from "../../testing";
import { newerWorkspaceFailure } from "./refusals";
import {
  NEWER_WORKSPACE_SENTENCE,
  createWorkspaceRoutes,
  newerWorkspaceSentence,
} from "./routes";
import type { GettingCurrent } from "./routes";

const WORKSPACE_ID = "agent-0123456789abcdef0123456789abcdef";

/** The routes of a workspace whose compatibility number this build does not
 * know, on a platform whose client gets current by `gettingCurrent`. */
function routesOfATooNewWorkspace(gettingCurrent: GettingCurrent) {
  return createWorkspaceRoutes(
    () => () =>
      Promise.resolve(
        forwardedResponse({
          schema: 1,
          template_ref: "minds-v99.0.0",
          operations: ["sharing.read"],
          compatibility: 99,
        }),
      ),
    () => null,
    gettingCurrent,
  );
}

describe("the refusal of a workspace that is too new for this build", () => {
  it("tells an installed app to update, and offers the app's own update", async () => {
    const routes = routesOfATooNewWorkspace("UPDATE_APP");

    const way = await routes.pathFor(WORKSPACE_ID, "sharing.read");
    const refusal = newerWorkspaceFailure(routes.gettingCurrent);

    expect(way).toEqual({
      path: "NEWER_WORKSPACE",
      failureDetail: NEWER_WORKSPACE_SENTENCE,
    });
    expect(NEWER_WORKSPACE_SENTENCE).toBe(
      "This workspace is on a newer version than this copy of Imbue Studio can work with. Update Imbue Studio, then try again.",
    );
    expect(refusal).toMatchObject({
      ok: false,
      status: 409,
      body: {
        error: NEWER_WORKSPACE_SENTENCE,
        code: "NEWER_WORKSPACE",
        remedy: "UPDATE_APP",
      },
    });
  });

  it("tells a page a server serves to reload, and names no update of an app it does not have", async () => {
    const routes = routesOfATooNewWorkspace("RELOAD_PAGE");
    const sentence =
      "This workspace is on a newer version than this copy of Imbue Studio can work with. Reload this page, then try again.";

    const way = await routes.pathFor(WORKSPACE_ID, "sharing.read");
    const call = await routes.call(WORKSPACE_ID, {
      operation: "sharing.read",
      method: "GET",
      path: "/api/workspace/sharing",
    });
    const refusal = newerWorkspaceFailure(
      routes.gettingCurrent,
      "NEWER_WORKSPACE",
    );

    expect(newerWorkspaceSentence("RELOAD_PAGE")).toBe(sentence);
    expect(way.failureDetail).toBe(sentence);
    expect(call).toMatchObject({
      reach: "NEWER_WORKSPACE",
      failureDetail: sentence,
    });
    expect(refusal).toEqual({
      ok: false,
      status: 409,
      body: {
        error: sentence,
        code: "NEWER_WORKSPACE",
        reason: "NEWER_WORKSPACE",
      },
      answeredBy: "upstream",
    });
  });
});
