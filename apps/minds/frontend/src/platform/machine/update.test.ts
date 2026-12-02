import { describe, expect, it } from "vitest";
import type { RequestResult } from "../result";
import { machineUpdate, machineUpdateRun } from "./fixtures.testing";
import type { OperationName } from "./operations";
import type { OperationSender } from "./sender";
import { createMachineUpdates } from "./update";

const AGENT = "agent-" + "d".repeat(32);

/** The update group over a sender that records what it is handed and
 * answers `answer`, and a kept status that records each version it is told. */
function harness(answer: RequestResult) {
  const sent: { workspaceId: string; operation: OperationName }[] = [];
  const versionsNamed: { workspaceId: string; installedVersion: string }[] = [];
  const sender: OperationSender = {
    read: async (workspaceId, operation) => {
      sent.push({ workspaceId, operation });
      return answer;
    },
    send: async () => {
      throw new Error("The update group sends nothing but its read.");
    },
  };
  const update = createMachineUpdates(sender, {
    dropStatusOfAnotherVersion: (workspaceId, installedVersion) => {
      versionsNamed.push({ workspaceId, installedVersion });
    },
  });
  return { update, sent, versionsNamed };
}

function answered(body: unknown): RequestResult {
  return { ok: true, status: 200, body: body as RequestResult["body"] };
}

const NOT_REACHED: RequestResult = {
  ok: false,
  status: 502,
  body: {
    code: "UPSTREAM_UNREACHABLE",
    error: "The machine did not answer.",
    detail: null,
  },
  answeredBy: "upstream",
};

describe("the read of the update of a machine's own software", () => {
  it("answers what the machine holds of its update", async () => {
    const held = machineUpdate({ last_run: machineUpdateRun() });
    const { update, sent } = harness(answered(held));

    const result = await update.read(AGENT);

    expect(result).toEqual({ ok: true, status: 200, body: held });
    expect(sent).toEqual([{ workspaceId: AGENT, operation: "update" }]);
  });

  it("tells the kept status which version the machine named as installed", async () => {
    const { update, versionsNamed } = harness(
      answered(machineUpdate({ installed_version: "0.3.0" })),
    );

    await update.read(AGENT);

    expect(versionsNamed).toEqual([
      { workspaceId: AGENT, installedVersion: "0.3.0" },
    ]);
  });

  it("answers the machine's refusal as it came, which names no version", async () => {
    const { update, versionsNamed } = harness(NOT_REACHED);

    expect(await update.read(AGENT)).toEqual(NOT_REACHED);
    expect(versionsNamed).toEqual([]);
  });

  it.each([
    ["is the update under a member", { update: machineUpdate() }],
    ["holds a member of another type", { ...machineUpdate(), activity: 7 }],
  ])(
    "answers a failure for an answer that %s, and names no version from it",
    async (_what, body) => {
      const { update, versionsNamed } = harness(answered(body));

      const result = await update.read(AGENT);

      expect(result).toMatchObject({
        ok: false,
        status: 502,
        answeredBy: "upstream",
      });
      expect(versionsNamed).toEqual([]);
    },
  );
});
