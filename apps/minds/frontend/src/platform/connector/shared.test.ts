import { describe, expect, it } from "vitest";
import { forwardedResponse, jsonResponse } from "../../testing";
import { connectorFetcher } from "../desktop/transport";
import { createConnectorSharedMethods } from "./shared";

interface Sent {
  path: string;
  method: string;
  body: unknown;
  headers: Headers;
  credentials: RequestCredentials | undefined;
}

/** The shared methods over the desktop's connector fetcher for one account,
 * with every request the local backend would receive recorded. */
function harness(answer: () => Response) {
  const sent: Sent[] = [];
  const methods = createConnectorSharedMethods(
    connectorFetcher(async (path, init) => {
      sent.push({
        path,
        method: init?.method ?? "GET",
        body:
          typeof init?.body === "string" && init.body !== ""
            ? JSON.parse(init.body)
            : null,
        headers: new Headers(init?.headers),
        credentials: init?.credentials,
      });
      return answer();
    }, "user-1"),
  );
  return { methods, sent };
}

describe("the connector's shared methods on the desktop", () => {
  it("send each operation under the account's pass-through, with the header a pass-through requires", async () => {
    const { methods, sent } = harness(() =>
      forwardedResponse({ email_enabled: true, in_app_enabled: true }),
    );

    await methods.notificationPreferences.get();
    await methods.notificationPreferences.set({
      email_enabled: false,
      in_app_enabled: true,
    });
    await methods.plan.set("explorer");
    await methods.workspaceKeys.mint("agent-abc");

    expect(sent.map((request) => `${request.method} ${request.path}`)).toEqual([
      "GET /ui/api/passthrough/connector/user-1/accounts/me/notification-preferences",
      "PUT /ui/api/passthrough/connector/user-1/accounts/me/notification-preferences",
      "POST /ui/api/passthrough/connector/user-1/account/plan",
      "POST /ui/api/passthrough/connector/user-1/keys/workspace-mint",
    ]);
    expect(sent.map((request) => request.body)).toEqual([
      null,
      { email_enabled: false, in_app_enabled: true },
      { plan: "explorer" },
      { workspace_id: "agent-abc" },
    ]);
    for (const request of sent) {
      expect(request.headers.get("X-Imbue-Studio-Passthrough")).toBe("1");
      expect(request.credentials).toBe("same-origin");
    }
  });

  it("answer the connector's typed body on success", async () => {
    const { methods } = harness(() =>
      forwardedResponse({ email_enabled: false, in_app_enabled: true }),
    );

    const result = await methods.notificationPreferences.get();

    expect(result).toEqual({
      ok: true,
      status: 200,
      body: { email_enabled: false, in_app_enabled: true },
    });
  });

  it("say the connector answered when a pass-through forwarded its refusal", async () => {
    const { methods } = harness(() =>
      forwardedResponse({ detail: "Invalid token" }, 401),
    );

    const result = await methods.plan.set("ally");

    expect(result).toEqual({
      ok: false,
      status: 401,
      body: { detail: "Invalid token" },
      answeredBy: "upstream",
    });
  });

  it("say the backend answered when the pass-through refused the request itself", async () => {
    const { methods } = harness(() =>
      jsonResponse(
        { error: "Not authenticated", code: "NOT_AUTHENTICATED" },
        401,
      ),
    );

    const result = await methods.plan.set("ally");

    expect(result).toEqual({
      ok: false,
      status: 401,
      body: { error: "Not authenticated", code: "NOT_AUTHENTICATED" },
      answeredBy: "backend",
    });
  });

  it("answer status 0 and never reject when no response arrived", async () => {
    const methods = createConnectorSharedMethods(async () => {
      throw new TypeError("Failed to fetch");
    });

    const result = await methods.plan.set("explorer");

    expect(result).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
  });
});
