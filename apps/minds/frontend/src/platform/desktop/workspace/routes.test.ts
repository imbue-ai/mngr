import { describe, expect, it } from "vitest";
import {
  forwardedResponse,
  forwardedTextResponse,
  jsonResponse,
  workspaceStatusResponse,
} from "../../../testing";
import {
  NEWER_WORKSPACE_SENTENCE,
  SUPPORTED_WORKSPACE_COMPATIBILITY,
  WORKSPACE_STATUS_KEPT_MS,
} from "../../workspace/routes";
import type { WorkspaceRouteRequest } from "../../workspace/routes";
import { desktopTransportOverFetch } from "../transport";
import { createDesktopWorkspaceRoutes } from "./routes";

const AGENT = "agent-" + "c".repeat(8);
const SHELL = `/ui/api/passthrough/workspace/${AGENT}/system_interface`;
const STATUS_PATH = `${SHELL}/api/workspace/status`;
const SHARING_PATH = `${SHELL}/api/workspace/sharing`;

const READ_SHARING: WorkspaceRouteRequest = {
  operation: "sharing.read",
  method: "GET",
  path: "/api/workspace/sharing",
};

interface Sent {
  path: string;
  method: string;
  body: unknown;
}

/** An answer of the local forward's own, which the pass-through forwards. */
function fromForward(reason: string): Response {
  const response = forwardedTextResponse("<html>offline</html>", 502);
  response.headers.set("X-Mngr-Forward-Reason", reason);
  return response;
}

/** The backend's own refusal of a window whose login with it has lapsed. */
const NOT_AUTHENTICATED = (): Response =>
  jsonResponse({ error: "Not authenticated", code: "NOT_AUTHENTICATED" }, 401);

/** The routes over the desktop's pass-through, with every request the local
 * backend would receive recorded and a clock the test moves. */
function harness(answers: Record<string, () => Response>) {
  const sent: Sent[] = [];
  const clock = { now: 0 };
  const routes = createDesktopWorkspaceRoutes(
    desktopTransportOverFetch(async (path, init) => {
      sent.push({
        path,
        method: init?.method ?? "GET",
        body: typeof init?.body === "string" ? JSON.parse(init.body) : null,
      });
      const answer = answers[path.split("?")[0]];
      if (answer === undefined) throw new Error(`no answer for ${path}`);
      return answer();
    }),
    () => clock.now,
  );
  return { routes, sent, clock };
}

describe("a workspace's status", () => {
  it("names the operations, the version and the compatibility number", async () => {
    const { routes } = harness({
      [STATUS_PATH]: () =>
        workspaceStatusResponse(["sharing.read"], { compatibility: 4 }),
    });
    const read = await routes.status(AGENT);
    expect(read.reach).toBe("SERVED");
    expect(read.status?.templateRef).toBe("minds-v1.2.3");
    expect([...(read.status?.operations ?? [])]).toEqual(["sharing.read"]);
    expect(read.status?.compatibility).toBe(4);
  });

  it("reads a status with no compatibility number as 1", async () => {
    const { routes } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse([]),
    });
    expect((await routes.status(AGENT)).status?.compatibility).toBe(1);
  });

  it.each([
    ["a 404", () => forwardedResponse({ error: "Not found" }, 404)],
    ["the workspace's page", () => forwardedTextResponse("<html></html>")],
    [
      "an earlier schema",
      () => forwardedResponse({ schema: 0, operations: [] }),
    ],
  ])(
    "reads %s as a workspace that serves no operation",
    async (_name, answer) => {
      const { routes } = harness({ [STATUS_PATH]: answer });
      const read = await routes.status(AGENT);
      expect(read).toEqual({
        reach: "NOT_SERVED",
        status: null,
        failureDetail: "",
        isTooNew: false,
        isLoginLapsed: false,
      });
      expect(await routes.pathFor(AGENT, "sharing.read")).toEqual({
        path: "OLDER_TEMPLATE",
        failureDetail: "",
      });
    },
  );

  it.each([
    [
      "a schema newer than this build reads",
      () => forwardedResponse({ schema: 2, operations: ["sharing.read"] }),
    ],
    [
      "a compatibility number that is not a number",
      () =>
        forwardedResponse({
          schema: 1,
          operations: ["sharing.read"],
          compatibility: "2",
        }),
    ],
    [
      "a compatibility number that is null",
      () =>
        forwardedResponse({
          schema: 1,
          operations: ["sharing.read"],
          compatibility: null,
        }),
    ],
    [
      "a higher compatibility number with operations in a shape it does not read",
      () =>
        forwardedResponse({
          schema: 1,
          operations: { "sharing.read": {} },
          compatibility: 2,
        }),
    ],
    [
      "a higher compatibility number with a version in a shape it does not read",
      () =>
        forwardedResponse({
          schema: 1,
          template_ref: 7,
          operations: ["sharing.read"],
          compatibility: 2,
        }),
    ],
  ])(
    "reads %s as a workspace too new for this build, never as one too old for the route",
    async (_name, answer) => {
      const { routes, sent } = harness({ [STATUS_PATH]: answer });

      expect(await routes.pathFor(AGENT, "sharing.read")).toEqual({
        path: "NEWER_WORKSPACE",
        failureDetail: NEWER_WORKSPACE_SENTENCE,
      });
      const call = await routes.call(AGENT, {
        operation: "sharing.read",
        method: "GET",
        path: "/api/workspace/sharing",
      });
      expect(call.reach).toBe("NEWER_WORKSPACE");
      expect(sent.map((request) => request.path)).toEqual([STATUS_PATH]);
    },
  );

  it("is kept for ten minutes and asked again after them", async () => {
    const { routes, sent, clock } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["sharing.read"]),
    });
    await routes.status(AGENT);
    clock.now = WORKSPACE_STATUS_KEPT_MS - 1;
    await routes.status(AGENT);
    expect(sent).toHaveLength(1);
    clock.now = WORKSPACE_STATUS_KEPT_MS;
    await routes.status(AGENT);
    expect(sent).toHaveLength(2);
  });

  it("is asked again when the clock was set back since it was kept", async () => {
    const { routes, sent, clock } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["sharing.read"]),
    });
    clock.now = WORKSPACE_STATUS_KEPT_MS;
    await routes.status(AGENT);
    clock.now = WORKSPACE_STATUS_KEPT_MS - 1;
    await routes.status(AGENT);
    expect(sent).toHaveLength(2);
    // What was read then is kept from the clock as it now stands.
    await routes.status(AGENT);
    expect(sent).toHaveLength(2);
  });

  it("is asked again when a fresh one is wanted or the kept one was forgotten", async () => {
    const { routes, sent } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["sharing.read"]),
    });
    await routes.status(AGENT);
    await routes.status(AGENT, { isFresh: true });
    expect(sent).toHaveLength(2);
    routes.forgetStatus(AGENT);
    await routes.status(AGENT);
    expect(sent).toHaveLength(3);
  });

  it("is not kept when the workspace could not be asked", async () => {
    let answer = (): Response => fromForward("UNREACHABLE");
    const { routes } = harness({ [STATUS_PATH]: () => answer() });
    const read = await routes.status(AGENT);
    expect(read.reach).toBe("NOT_REACHED");
    expect(read.failureDetail).toBe("the forward answered UNREACHABLE");
    answer = () => workspaceStatusResponse(["sharing.read"]);
    expect((await routes.status(AGENT)).reach).toBe("SERVED");
  });

  it.each([400, 403, 500, 503])(
    "reads a status the shell answered with a %i as a workspace not reached, never as one from before the routes",
    async (status) => {
      let answer = (): Response => forwardedResponse({ error: "boom" }, status);
      const { routes } = harness({ [STATUS_PATH]: () => answer() });

      expect(await routes.status(AGENT)).toEqual({
        reach: "NOT_REACHED",
        status: null,
        failureDetail: `the workspace answered its status with HTTP ${status}`,
        isTooNew: false,
        isLoginLapsed: false,
      });
      expect((await routes.pathFor(AGENT, "sharing.read")).path).toBe(
        "NOT_REACHED",
      );
      // The fault is not kept.
      answer = () => workspaceStatusResponse(["sharing.read"]);
      expect((await routes.status(AGENT)).reach).toBe("SERVED");
    },
  );

  it("reads an answer of the backend's own as a workspace not reached", async () => {
    const { routes } = harness({
      [STATUS_PATH]: () => jsonResponse({ error: "No forward" }, 502),
    });
    const read = await routes.status(AGENT);
    expect(read.reach).toBe("NOT_REACHED");
    expect(read.failureDetail).toBe(
      "the app did not pass the request on (HTTP 502)",
    );
    expect(read.isLoginLapsed).toBe(false);
  });

  it("reads the backend's own 401 as this window's login having lapsed, and sends the workspace nothing more", async () => {
    const { routes, sent } = harness({
      [STATUS_PATH]: () => NOT_AUTHENTICATED(),
    });

    expect(await routes.status(AGENT)).toEqual({
      reach: "NOT_REACHED",
      status: null,
      failureDetail:
        "this client's login with what carries the request has lapsed",
      isTooNew: false,
      isLoginLapsed: true,
    });
    expect(await routes.call(AGENT, READ_SHARING)).toMatchObject({
      reach: "NOT_REACHED",
      isLoginLapsed: true,
    });
    // A way of its own, so that no chooser takes it for a workspace that
    // is down or for one on an older template.
    expect(await routes.pathFor(AGENT, "sharing.read")).toEqual({
      path: "LOGIN_LAPSED",
      failureDetail:
        "this client's login with what carries the request has lapsed",
    });
    expect(sent.map((request) => request.path)).toEqual([
      STATUS_PATH,
      STATUS_PATH,
      STATUS_PATH,
    ]);
  });
});

describe("which way an operation goes", () => {
  it("is the route for an operation the workspace names", async () => {
    const { routes } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["sharing.read"]),
    });
    expect((await routes.pathFor(AGENT, "sharing.read")).path).toBe("ROUTE");
    expect((await routes.pathFor(AGENT, "profile.write")).path).toBe(
      "OLDER_TEMPLATE",
    );
  });

  it("is never the older path for a workspace with a higher compatibility number", async () => {
    const { routes } = harness({
      [STATUS_PATH]: () =>
        workspaceStatusResponse([], {
          compatibility: SUPPORTED_WORKSPACE_COMPATIBILITY + 1,
        }),
    });
    expect(await routes.pathFor(AGENT, "sharing.read")).toEqual({
      path: "NEWER_WORKSPACE",
      failureDetail: NEWER_WORKSPACE_SENTENCE,
    });
    expect((await routes.call(AGENT, READ_SHARING)).reach).toBe(
      "NEWER_WORKSPACE",
    );
  });

  it("is never the older path for a workspace once read as too new whose status goes unanswered", async () => {
    let answer = (): Response =>
      workspaceStatusResponse([], {
        compatibility: SUPPORTED_WORKSPACE_COMPATIBILITY + 1,
      });
    const { routes, sent } = harness({ [STATUS_PATH]: () => answer() });
    await routes.status(AGENT);

    for (const unanswered of [
      () => fromForward("UNREACHABLE"),
      () => forwardedTextResponse("<html>workspace</html>"),
      () => forwardedResponse({ detail: "Not found" }, 404),
    ]) {
      answer = unanswered;
      routes.forgetStatus(AGENT);
      expect(await routes.pathFor(AGENT, "sharing.read")).toEqual({
        path: "NEWER_WORKSPACE",
        failureDetail: NEWER_WORKSPACE_SENTENCE,
      });
      expect((await routes.call(AGENT, READ_SHARING)).reach).toBe(
        "NEWER_WORKSPACE",
      );
    }
    expect(new Set(sent.map((request) => request.path))).toEqual(
      new Set([STATUS_PATH]),
    );

    // Only a status this build knows ends it.
    answer = () => workspaceStatusResponse(["sharing.read"]);
    routes.forgetStatus(AGENT);
    expect((await routes.pathFor(AGENT, "sharing.read")).path).toBe("ROUTE");
  });

  it("says why a workspace could not be asked", async () => {
    const { routes } = harness({
      [STATUS_PATH]: () => fromForward("UNREACHABLE"),
    });
    expect(await routes.pathFor(AGENT, "sharing.read")).toEqual({
      path: "NOT_REACHED",
      failureDetail: "the forward answered UNREACHABLE",
    });
  });
});

describe("a call of a workspace route", () => {
  it("answers what the route answered", async () => {
    const { routes, sent } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["sharing.read"]),
      [SHARING_PATH]: () => forwardedResponse({ grants: {} }),
    });
    const call = await routes.call(AGENT, READ_SHARING);
    expect(call).toEqual({
      reach: "SERVED",
      answer: { grants: {} },
      status: 200,
      refusal: null,
      failureDetail: "",
      isLoginLapsed: false,
    });
    expect(sent.map((request) => request.path)).toEqual([
      STATUS_PATH,
      SHARING_PATH,
    ]);
  });

  it("sends the body as JSON and the query on the path", async () => {
    const { routes, sent } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["profile.write"]),
      [`${SHELL}/api/workspace/profile`]: () =>
        forwardedResponse({ is_written: true }),
    });
    await routes.call(AGENT, {
      operation: "profile.write",
      method: "PUT",
      path: "/api/workspace/profile",
      body: { name: "Ada" },
      query: { check: "1" },
    });
    expect(sent[1]).toEqual({
      path: `${SHELL}/api/workspace/profile?check=1`,
      method: "PUT",
      body: { name: "Ada" },
    });
  });

  it("sends nothing for an operation the workspace does not name", async () => {
    const { routes, sent } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["profile.write"]),
    });
    const call = await routes.call(AGENT, READ_SHARING);
    expect(call.reach).toBe("NOT_SERVED");
    expect(sent).toHaveLength(1);
  });

  it("sends nothing to a workspace it could not ask", async () => {
    const { routes, sent } = harness({
      [STATUS_PATH]: () => fromForward("UNREACHABLE"),
    });
    const call = await routes.call(AGENT, READ_SHARING);
    expect(call.reach).toBe("NOT_REACHED");
    expect(call.failureDetail).toBe("the forward answered UNREACHABLE");
    expect(sent).toHaveLength(1);
  });

  it("sends nothing to a workspace with a higher compatibility number", async () => {
    const { routes, sent } = harness({
      [STATUS_PATH]: () =>
        workspaceStatusResponse(["sharing.read"], {
          compatibility: SUPPORTED_WORKSPACE_COMPATIBILITY + 1,
        }),
    });
    const call = await routes.call(AGENT, READ_SHARING);
    expect(call.reach).toBe("NEWER_WORKSPACE");
    expect(call.failureDetail).toBe(NEWER_WORKSPACE_SENTENCE);
    expect(sent).toHaveLength(1);
  });

  /** A workspace whose first status names the sharing read, whose sharing
   * route answers 404, and whose every later status is `laterStatus`. */
  function routeGone(laterStatus: () => Response) {
    let statusReads = 0;
    return harness({
      [STATUS_PATH]: () => {
        statusReads += 1;
        return statusReads === 1
          ? workspaceStatusResponse(["sharing.read"])
          : laterStatus();
      },
      [SHARING_PATH]: () => forwardedResponse({ error: "Not found" }, 404),
    });
  }

  it.each([
    [
      "a route that is gone when the workspace no longer names the operation",
      () => workspaceStatusResponse(["profile.write"]),
      { reach: "NOT_SERVED", status: null, failureDetail: "" },
    ],
    [
      "a workspace too new for this build when its status now says so",
      () =>
        workspaceStatusResponse(["sharing.read"], {
          compatibility: SUPPORTED_WORKSPACE_COMPATIBILITY + 1,
        }),
      {
        reach: "NEWER_WORKSPACE",
        status: null,
        failureDetail: NEWER_WORKSPACE_SENTENCE,
      },
    ],
    [
      "a workspace not reached when its status cannot be asked",
      () => fromForward("UNREACHABLE"),
      {
        reach: "NOT_REACHED",
        status: null,
        failureDetail: "the forward answered UNREACHABLE",
      },
    ],
    [
      "a failure when the workspace still names the operation",
      () => workspaceStatusResponse(["sharing.read"]),
      {
        reach: "FAILED",
        status: 404,
        failureDetail:
          "the workspace names sharing.read and answered GET /api/workspace/sharing with HTTP 404",
      },
    ],
  ])(
    "asks the status afresh after a 404 of a route it named, and reads it as %s",
    async (_name, laterStatus, reading) => {
      const { routes, sent } = routeGone(laterStatus);

      expect(await routes.call(AGENT, READ_SHARING)).toEqual({
        answer: null,
        refusal: null,
        isLoginLapsed: false,
        ...reading,
      });

      expect(sent.map((request) => request.path)).toEqual([
        STATUS_PATH,
        SHARING_PATH,
        STATUS_PATH,
      ]);
    },
  );

  it("keeps nothing of a status that named a route that is gone when the workspace cannot be asked again", async () => {
    const { routes, sent } = routeGone(() => fromForward("UNREACHABLE"));
    await routes.call(AGENT, READ_SHARING);
    sent.length = 0;

    expect((await routes.call(AGENT, READ_SHARING)).reach).toBe("NOT_REACHED");

    // The status is asked, and the route it once named is not.
    expect(sent.map((request) => request.path)).toEqual([STATUS_PATH]);
  });

  it("answers a refusal with its code, its sentence and its body", async () => {
    const body = {
      code: "INVALID_GRANTS",
      detail: "No such scope.",
      refusals: [],
    };
    const { routes } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["sharing.read"]),
      [SHARING_PATH]: () => forwardedResponse(body, 422),
    });
    const call = await routes.call(AGENT, READ_SHARING);
    expect(call.reach).toBe("SERVED");
    expect(call.answer).toBeNull();
    expect(call.refusal).toEqual({
      status: 422,
      code: "INVALID_GRANTS",
      detail: "No such scope.",
      body,
    });
  });

  it("reads a refusal with no JSON as its status alone", async () => {
    const { routes } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["sharing.read"]),
      [SHARING_PATH]: () => forwardedTextResponse("", 403),
    });
    expect((await routes.call(AGENT, READ_SHARING)).refusal).toEqual({
      status: 403,
      code: "",
      detail: "HTTP 403",
      body: {},
    });
  });

  it("reports a 5xx as a failure with what the route said", async () => {
    const { routes } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["sharing.read"]),
      [SHARING_PATH]: () => forwardedResponse({ detail: "disk full" }, 500),
    });
    const call = await routes.call(AGENT, READ_SHARING);
    expect(call.reach).toBe("FAILED");
    expect(call.status).toBe(500);
    expect(call.failureDetail).toBe("disk full");
  });

  it("reports a 2xx it cannot read as a failure", async () => {
    const { routes } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["sharing.read"]),
      [SHARING_PATH]: () => forwardedTextResponse("<html></html>"),
    });
    const call = await routes.call(AGENT, READ_SHARING);
    expect(call.reach).toBe("FAILED");
    expect(call.failureDetail).toBe(
      "the workspace answered GET /api/workspace/sharing with something this app cannot read",
    );
  });

  it("reads a forward that answered the call itself as a workspace not reached", async () => {
    const { routes } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["sharing.read"]),
      [SHARING_PATH]: () => fromForward("NO_ROUTE"),
    });
    const call = await routes.call(AGENT, READ_SHARING);
    expect(call.reach).toBe("NOT_REACHED");
    expect(call.failureDetail).toBe("the forward answered NO_ROUTE");
  });

  it("reads the backend's own refusal of a workspace that is too new as that refusal, and asks the status again", async () => {
    let statusReads = 0;
    const { routes, sent } = harness({
      [STATUS_PATH]: () => {
        statusReads += 1;
        return workspaceStatusResponse(
          ["sharing.read"],
          statusReads === 1
            ? {}
            : { compatibility: SUPPORTED_WORKSPACE_COMPATIBILITY + 1 },
        );
      },
      [SHARING_PATH]: () =>
        jsonResponse(
          {
            error: NEWER_WORKSPACE_SENTENCE,
            code: "NEWER_WORKSPACE",
            remedy: "UPDATE_APP",
          },
          409,
        ),
    });

    expect(await routes.call(AGENT, READ_SHARING)).toMatchObject({
      reach: "NEWER_WORKSPACE",
      answer: null,
      failureDetail: NEWER_WORKSPACE_SENTENCE,
    });
    expect((await routes.pathFor(AGENT, "sharing.read")).path).toBe(
      "NEWER_WORKSPACE",
    );
    expect(sent.map((request) => request.path)).toEqual([
      STATUS_PATH,
      SHARING_PATH,
      STATUS_PATH,
    ]);
  });

  it("reads the backend's own 401 of the call as this window's login having lapsed", async () => {
    const { routes } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["sharing.read"]),
      [SHARING_PATH]: () => NOT_AUTHENTICATED(),
    });

    expect(await routes.call(AGENT, READ_SHARING)).toEqual({
      reach: "NOT_REACHED",
      answer: null,
      status: null,
      refusal: null,
      failureDetail:
        "this client's login with what carries the request has lapsed",
      isLoginLapsed: true,
    });
  });

  it("reads a 401 the workspace itself answered as the route's refusal, and no lapse of the window's login", async () => {
    const { routes } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["sharing.read"]),
      [SHARING_PATH]: () => forwardedResponse({ detail: "Sign in." }, 401),
    });

    expect(await routes.call(AGENT, READ_SHARING)).toMatchObject({
      reach: "SERVED",
      refusal: { status: 401, detail: "Sign in." },
      isLoginLapsed: false,
    });
  });

  it("reads any other refusal of the backend's own as a workspace not reached", async () => {
    const { routes } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["sharing.read"]),
      [SHARING_PATH]: () =>
        jsonResponse(
          { error: "Not authenticated", code: "NOT_AUTHENTICATED" },
          409,
        ),
    });

    expect(await routes.call(AGENT, READ_SHARING)).toMatchObject({
      reach: "NOT_REACHED",
      isLoginLapsed: false,
    });
  });

  it("reads a request that got no response as a workspace not reached", async () => {
    const { routes } = harness({
      [STATUS_PATH]: () => workspaceStatusResponse(["sharing.read"]),
      [SHARING_PATH]: () => {
        throw new Error("Failed to fetch");
      },
    });
    const call = await routes.call(AGENT, READ_SHARING);
    expect(call.reach).toBe("NOT_REACHED");
    expect(call.failureDetail).toBe("Failed to fetch");
  });
});
