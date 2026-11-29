import { describe, expect, it } from "vitest";
import { forwardedResponse, jsonResponse } from "../../testing";
import { PASSTHROUGH_HEADER, machineDoorwayFetcher } from "../desktop/transport";
import { UPSTREAM_MARK_HEADER } from "../result";
import { createMachineDoorway } from "./doorway";

const AGENT = "agent-" + "d".repeat(32);
const STATUS = {
  doorway_version: "0.1.0",
  latchkey_version: "3.26.0",
  generation: 2,
  role: "machine",
  operations: [],
  catalog_version: null,
  agent_listener: { state: "SERVING", reason: null },
  signed_listener: { state: "CLOSED" },
  credential_store: "READABLE",
  plugins: [{ name: "strava", state: "LOADED" }],
};

interface Sent {
  path: string;
  method: string;
  passthroughHeader: string | null;
}

/** The doorway client over the desktop's machine pass-through, with every
 * request the local backend would receive recorded. */
function harness(answer: () => Response | Promise<Response>) {
  const sent: Sent[] = [];
  const doorway = createMachineDoorway((workspaceId) =>
    machineDoorwayFetcher(async (path, init) => {
      sent.push({
        path,
        method: init?.method ?? "GET",
        passthroughHeader: new Headers(init?.headers).get(PASSTHROUGH_HEADER),
      });
      return answer();
    }, workspaceId),
  );
  return { doorway, sent };
}

describe("the doorway of a workspace's machine", () => {
  it("reads the status through the machine pass-through", async () => {
    const { doorway, sent } = harness(() => forwardedResponse(STATUS));

    const result = await doorway.status(AGENT);

    expect(result).toEqual({ ok: true, status: 200, body: STATUS });
    expect(sent).toEqual([
      {
        path: `/ui/api/passthrough/machine/${AGENT}/doorway/v1/status`,
        method: "GET",
        passthroughHeader: "1",
      },
    ]);
  });

  it("keeps a field and a word a newer doorway sends that this build does not know", async () => {
    const newer = {
      ...STATUS,
      credential_store: "SEALED",
      operations: ["grant"],
      something_new: 7,
    };
    const { doorway } = harness(() => forwardedResponse(newer));

    const result = await doorway.status(AGENT);

    expect(result.ok && result.body).toEqual(newer);
  });

  it("answers the backend's own refusal for a machine that runs no doorway", async () => {
    const { doorway } = harness(() =>
      jsonResponse(
        { error: "This workspace's machine runs no doorway", code: "NO_DOORWAY" },
        409,
      ),
    );

    const result = await doorway.status(AGENT);

    expect(result).toEqual({
      ok: false,
      status: 409,
      body: {
        error: "This workspace's machine runs no doorway",
        code: "NO_DOORWAY",
      },
      answeredBy: "backend",
    });
  });

  it("answers a failure for a status that is not JSON", async () => {
    const { doorway } = harness(
      () => new Response("not json", { headers: { [UPSTREAM_MARK_HEADER]: "1" } }),
    );

    const result = await doorway.status(AGENT);

    expect(result.ok).toBe(false);
    expect(result.status).toBe(502);
  });

  it("answers status 0 when no response arrived", async () => {
    const { doorway } = harness(() => Promise.reject(new Error("offline")));

    const result = await doorway.status(AGENT);

    expect(result).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
  });
});
