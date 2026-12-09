// The web's connector fetcher over a fake of the page's own origin: what it
// sends, how it renews a lapsed session, and that a failure reads to the
// shared readers as it does on the desktop.

import { describe, expect, it } from "vitest";
import { jsonResponse } from "../../testing";
import { connectorResult, createConnectorApi } from "../connector/api";
import {
  connectorFailureOf,
  connectorReadFailureKindOf,
} from "../connector/failure";
import { requestJson } from "../result";
import type { Fetcher, RequestResult } from "../result";
import { CLIENT_HEADER, createWebConnectorFetcher } from "./transport";

const REFRESH = "POST /accounts/auth/session/refresh";
const NO_SESSION = { detail: "Missing Bearer credentials" };

interface Sent {
  line: string;
  init: RequestInit | undefined;
}

function origin(
  answer: (line: string, count: number) => Response | Promise<Response>,
) {
  const sent: Sent[] = [];
  let sessionGoneCount = 0;
  let desktopUpdateRequiredCount = 0;
  const page: Fetcher = async (path, init) => {
    const line = `${init?.method ?? "GET"} ${path}`;
    sent.push({ line, init });
    return answer(line, sent.filter((each) => each.line === line).length);
  };
  const fetcher = createWebConnectorFetcher({
    fetch: page,
    deployId: "deploy-7",
    onSessionGone: () => {
      sessionGoneCount += 1;
    },
    onDesktopUpdateRequired: () => {
      desktopUpdateRequiredCount += 1;
    },
  });
  return {
    fetcher,
    sent,
    lines: () => sent.map((each) => each.line),
    sessionGoneCount: () => sessionGoneCount,
    desktopUpdateRequiredCount: () => desktopUpdateRequiredCount,
  };
}

function failed(result: RequestResult) {
  if (result.ok) throw new Error("expected a failure");
  return result;
}

describe("createWebConnectorFetcher", () => {
  it("sends the session's cookies and names the client, beside what the caller sent", async () => {
    const page = origin(() => jsonResponse({ plan: "ally" }));

    const result = await requestJson(page.fetcher, "/account/plan", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: '{"plan_name":"ally"}',
    });

    expect(result).toEqual({ ok: true, status: 200, body: { plan: "ally" } });
    const init = page.sent[0].init;
    const headers = new Headers(init?.headers);
    expect(init?.credentials).toBe("same-origin");
    expect(headers.get(CLIENT_HEADER)).toBe("web/deploy-7");
    expect(headers.get("Content-Type")).toBe("application/json");
    expect(init?.body).toBe('{"plan_name":"ally"}');
  });

  it("carries the calls of the typed connector client", async () => {
    const page = origin(() =>
      jsonResponse({ preferences: { share_invitations: true } }),
    );

    const result = await connectorResult(
      createConnectorApi(page.fetcher).GET(
        "/accounts/me/notification-preferences",
      ),
    );

    expect(result.ok).toBe(true);
    expect(page.lines()).toEqual(["GET /accounts/me/notification-preferences"]);
  });

  it("marks a refusal as the connector's own, so the shared readers read it as on the desktop", async () => {
    const page = origin(() =>
      jsonResponse(
        {
          detail: {
            code: "email_not_verified",
            message: "Verify your email address first.",
            email: "owner@example.com",
          },
        },
        403,
      ),
    );

    const result = failed(await requestJson(page.fetcher, "/account"));

    expect(result.answeredBy).toBe("upstream");
    expect(connectorReadFailureKindOf(result)).toBe("EMAIL_NOT_VERIFIED");
    expect(connectorFailureOf(result)).toEqual({
      code: "email_not_verified",
      message: "Verify your email address first.",
      fields: { email: "owner@example.com" },
    });
  });

  it("reads a deploy that refuses this build as a client that is too old", async () => {
    const page = origin(() =>
      jsonResponse({ detail: "Reload the page." }, 426),
    );

    const result = failed(await requestJson(page.fetcher, "/account"));

    expect(connectorReadFailureKindOf(result)).toBe("CLIENT_TOO_OLD");
  });

  it("renews the session once on a 401 and sends the request once more", async () => {
    const page = origin((line, count) => {
      if (line === REFRESH) return jsonResponse({}, 200);
      return count === 1
        ? jsonResponse(NO_SESSION, 401)
        : jsonResponse({ user_id: "user-owner-9c21" });
    });

    const result = await requestJson(page.fetcher, "/account");

    expect(result).toEqual({
      ok: true,
      status: 200,
      body: { user_id: "user-owner-9c21" },
    });
    expect(page.lines()).toEqual(["GET /account", REFRESH, "GET /account"]);
    expect(page.sent[1].init?.credentials).toBe("same-origin");
    expect(new Headers(page.sent[1].init?.headers).get(CLIENT_HEADER)).toBe(
      "web/deploy-7",
    );
    expect(page.sessionGoneCount()).toBe(0);
  });

  it("sends the request no third time when the connector refuses it again", async () => {
    const page = origin((line) =>
      line === REFRESH ? jsonResponse({}, 200) : jsonResponse(NO_SESSION, 401),
    );

    const result = failed(await requestJson(page.fetcher, "/account"));

    expect(result.status).toBe(401);
    expect(page.lines()).toEqual(["GET /account", REFRESH, "GET /account"]);
  });

  it("answers the 401 when the connector will not renew the session, which reads as a rejected session", async () => {
    const page = origin((line) =>
      line === REFRESH
        ? jsonResponse({ message: "unauthorised" }, 401)
        : jsonResponse(NO_SESSION, 401),
    );

    const result = failed(await requestJson(page.fetcher, "/account"));

    expect(result).toMatchObject({
      status: 401,
      body: NO_SESSION,
      answeredBy: "upstream",
    });
    expect(connectorReadFailureKindOf(result)).toBe("SESSION_REJECTED");
    expect(page.lines()).toEqual(["GET /account", REFRESH]);
    expect(page.sessionGoneCount()).toBe(1);
  });

  it("answers the renewal's own failure when it gave no verdict on the session", async () => {
    const page = origin((line) =>
      line === REFRESH
        ? jsonResponse({ detail: "Bad gateway" }, 502)
        : jsonResponse(NO_SESSION, 401),
    );

    const result = failed(await requestJson(page.fetcher, "/account"));

    expect(result.status).toBe(502);
    expect(connectorReadFailureKindOf(result)).toBe("FAILED");
    expect(page.sessionGoneCount()).toBe(0);
  });

  it("renews the session once for requests that met its lapse together", async () => {
    let isRenewed = false;
    const page = origin((line) => {
      if (line === REFRESH) {
        isRenewed = true;
        return jsonResponse({}, 200);
      }
      return isRenewed ? jsonResponse({}) : jsonResponse(NO_SESSION, 401);
    });

    const results = await Promise.all([
      requestJson(page.fetcher, "/account"),
      requestJson(page.fetcher, "/workspaces"),
    ]);

    expect(results.map((result) => result.status)).toEqual([200, 200]);
    expect(page.lines().filter((line) => line === REFRESH)).toHaveLength(1);
  });

  it("hands on an answer with no content, which a browser gives an empty body all the same", async () => {
    // A browser's 204 holds a body that is a stream with nothing in it, and
    // not the null a response made here would hold.
    const emptyBody = new ReadableStream<Uint8Array>({
      start: (controller) => controller.close(),
    });
    const noContent = {
      ok: true,
      status: 204,
      statusText: "No Content",
      headers: new Headers(),
      body: emptyBody,
    } as unknown as Response;
    const { fetcher } = origin(() => noContent);

    const result = await requestJson(fetcher, "/share/confirm", {
      method: "POST",
    });

    expect(result).toEqual({ ok: true, status: 204, body: null });
  });

  it("reads a request nothing answered as nobody's", async () => {
    const page = origin(() => {
      throw new TypeError("Failed to fetch");
    });

    const result = failed(await requestJson(page.fetcher, "/account"));

    expect(result).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
    expect(connectorReadFailureKindOf(result)).toBe("FAILED");
  });

  it("says so when the connector refuses a request for a desktop that has to update, and hands the refusal on whole", async () => {
    const page = origin(() =>
      jsonResponse(
        {
          detail: {
            code: "desktop_update_required",
            message: "Update Imbue Studio on your computers first.",
          },
        },
        409,
      ),
    );

    const result = failed(await requestJson(page.fetcher, "/hosts"));

    expect(page.desktopUpdateRequiredCount()).toBe(1);
    expect(result.status).toBe(409);
    expect(connectorFailureOf(result)).toMatchObject({
      code: "desktop_update_required",
      message: "Update Imbue Studio on your computers first.",
    });
    // The refusal says nothing against the session, so nothing is renewed.
    expect(page.lines()).toEqual(["GET /hosts"]);
    expect(page.sessionGoneCount()).toBe(0);
  });

  it("reads no other conflict as a desktop that has to update", async () => {
    const coded = origin(() =>
      jsonResponse(
        { detail: { code: "lease_active", message: "Still leased." } },
        409,
      ),
    );
    const worded = origin(() => jsonResponse({ detail: "A conflict." }, 409));
    const unreadable = origin(() => new Response("<html>", { status: 409 }));

    for (const page of [coded, worded, unreadable]) {
      failed(await requestJson(page.fetcher, "/hosts"));
      expect(page.desktopUpdateRequiredCount()).toBe(0);
    }
  });
});
