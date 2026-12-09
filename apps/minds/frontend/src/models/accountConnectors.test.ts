import { describe, expect, it } from "vitest";
import type { AccountConnectorsSetting } from "../platform/workspace/accountConnectors";
import { platformOverFetch } from "../testing";
import { AccountConnectorsModel } from "./accountConnectors";
import type { HandAnsweredConnectors } from "./accountConnectors.testing";
import {
  CONNECTORS_OFF,
  CONNECTORS_ON,
  handAnsweredConnectors,
  platformWithConnectors,
} from "./accountConnectors.testing";

const AGENT = "agent-" + "c".repeat(8);

/** A model whose requests are answered by hand: the one that has waited longest, or the one sent last. */
function harness(): Omit<HandAnsweredConnectors, "client"> & { model: AccountConnectorsModel; redraws: () => number } {
  const { client, sent, answer, answerNewest } = handAnsweredConnectors();
  let redrawCount = 0;
  // The desktop's adapter, with the one group the model asks answered by hand.
  const desktop = platformOverFetch(() => Promise.reject(new Error("the model asks nothing else")));
  const model = new AccountConnectorsModel(AGENT, {
    platform: platformWithConnectors(desktop, client),
    redraw: () => {
      redrawCount += 1;
    },
  });
  return { model, sent, answer, answerNewest, redraws: () => redrawCount };
}

async function readyHarness(setting: AccountConnectorsSetting): Promise<ReturnType<typeof harness>> {
  const built = harness();
  const loading = built.model.load();
  await built.answer({ ok: true, status: 200, body: setting });
  await loading;
  return built;
}

describe("AccountConnectorsModel", () => {
  it("is loading until the workspace answers, then ready with its setting", async () => {
    const { model, sent, answer, redraws } = harness();
    const loading = model.load();
    expect(model.status).toBe("loading");
    expect(model.isOn).toBeNull();
    expect(sent).toEqual([{ workspaceId: AGENT, method: "GET", body: null }]);

    await answer({ ok: true, status: 200, body: CONNECTORS_ON });
    await loading;

    expect(model.status).toBe("ready");
    expect(model.isOn).toBe(true);
    expect(redraws()).toBe(1);
  });

  it("is unavailable for a workspace that gave no setting", async () => {
    const { model, answer } = harness();
    const loading = model.load();
    await answer({ ok: false, status: 502, body: { error: "Couldn't reach it.", code: "UNREACHABLE" } });
    await loading;

    expect(model.status).toBe("unavailable");
    expect(model.isOn).toBeNull();
  });

  it.each([
    [true, CONNECTORS_OFF, CONNECTORS_ON],
    [false, CONNECTORS_ON, CONNECTORS_OFF],
  ])("shows a flip (to on: %s) at once, writes it, and takes the workspace's answer", async (isOn, before, after) => {
    const { model, sent, answer } = await readyHarness(before);

    const flipping = model.flip(isOn);
    expect(model.isOn).toBe(isOn);
    expect(model.isWriting).toBe(true);
    expect(sent.at(-1)).toEqual({ workspaceId: AGENT, method: "PUT", body: isOn });

    await answer({ ok: true, status: 200, body: after });
    await flipping;

    expect(model.setting).toEqual(after);
    expect(model.isWriting).toBe(false);
    expect(model.writeError).toBeNull();
  });

  it("puts the switch back and says why when its write fails", async () => {
    const { model, answer } = await readyHarness(CONNECTORS_OFF);

    const flipping = model.flip(true);
    expect(model.isOn).toBe(true);
    await answer({
      ok: false,
      status: 502,
      body: { error: "Couldn't reach it.", code: "UNREACHABLE", detail: "The app is not running." },
    });
    await flipping;

    expect(model.setting).toEqual(CONNECTORS_OFF);
    expect(model.isWriting).toBe(false);
    expect(model.writeError?.message).toBe("Couldn't reach it.");
    expect(model.writeError?.details).toContain("The app is not running.");

    // The next flip clears the reason while its own write is out.
    void model.flip(true);
    expect(model.writeError).toBeNull();
  });

  it("words a write that got no sentence back itself", async () => {
    const { model, answer } = await readyHarness(CONNECTORS_OFF);

    const flipping = model.flip(true);
    await answer({ ok: false, status: 500, body: null });
    await flipping;

    expect(model.writeError?.message).toContain("Couldn't save this workspace's connectors setting");
  });

  it("drops a second flip while a write is still out, and a flip before the workspace has answered", async () => {
    const { model, sent } = await readyHarness(CONNECTORS_OFF);

    void model.flip(true);
    void model.flip(false);

    expect(sent.filter((request) => request.method === "PUT")).toHaveLength(1);
    expect(model.isOn).toBe(true);

    const unread = harness();
    void unread.model.flip(true);
    expect(unread.sent).toEqual([]);
  });

  it("reads the setting again when asked, showing what it last read meanwhile", async () => {
    const { model, answer } = await readyHarness(CONNECTORS_OFF);

    const reading = model.load();
    expect(model.status).toBe("ready");
    expect(model.isOn).toBe(false);
    // The chat turned the connectors on since the first read.
    await answer({ ok: true, status: 200, body: CONNECTORS_ON });
    await reading;

    expect(model.isOn).toBe(true);
  });

  it("drops the answer of a read that a flip overtook: the write answers the newer setting", async () => {
    const { model, answer } = await readyHarness(CONNECTORS_OFF);

    const reading = model.load();
    const flipping = model.flip(true);
    await answer({ ok: true, status: 200, body: CONNECTORS_OFF });
    await reading;
    expect(model.isOn).toBe(true);
    expect(model.isWriting).toBe(true);

    await answer({ ok: true, status: 200, body: CONNECTORS_ON });
    await flipping;
    expect(model.setting).toEqual(CONNECTORS_ON);
  });

  it("drops the answer of a read that arrives after the answer of a flip sent later", async () => {
    const { model, answer, answerNewest, redraws } = await readyHarness(CONNECTORS_OFF);

    const reading = model.load();
    const flipping = model.flip(true);
    await answerNewest({ ok: true, status: 200, body: CONNECTORS_ON });
    await flipping;
    expect(model.isWriting).toBe(false);
    const redrawsAfterWrite = redraws();

    await answer({ ok: true, status: 200, body: CONNECTORS_OFF });
    await reading;

    expect(model.setting).toEqual(CONNECTORS_ON);
    expect(redraws()).toBe(redrawsAfterWrite);
  });

  it("takes a read that arrives after a flip that failed: the write answered no setting", async () => {
    const { model, answer, answerNewest } = await readyHarness(CONNECTORS_OFF);

    const reading = model.load();
    const flipping = model.flip(true);
    await answerNewest({ ok: false, status: 502, body: { error: "Couldn't reach it.", code: "UNREACHABLE" } });
    await flipping;
    expect(model.setting).toEqual(CONNECTORS_OFF);

    // The chat turned the connectors on before the read.
    await answer({ ok: true, status: 200, body: CONNECTORS_ON });
    await reading;

    expect(model.setting).toEqual(CONNECTORS_ON);
  });

  it("drops the answer of a read that arrives after the answer of a read sent later", async () => {
    const { model, answer, answerNewest, redraws } = await readyHarness(CONNECTORS_OFF);

    const firstRead = model.load();
    const secondRead = model.load();
    // The chat turned the connectors on between the two reads.
    await answerNewest({ ok: true, status: 200, body: CONNECTORS_ON });
    await secondRead;
    expect(model.setting).toEqual(CONNECTORS_ON);
    const redrawsAfterSecondRead = redraws();

    await answer({ ok: false, status: 502, body: { error: "Couldn't reach it.", code: "UNREACHABLE" } });
    await firstRead;

    expect(model.status).toBe("ready");
    expect(model.setting).toEqual(CONNECTORS_ON);
    expect(redraws()).toBe(redrawsAfterSecondRead);
  });

  it("takes each of two reads that are answered in the order they were sent", async () => {
    const { model, answer } = await readyHarness(CONNECTORS_OFF);

    const firstRead = model.load();
    const secondRead = model.load();
    await answer({ ok: true, status: 200, body: CONNECTORS_ON });
    await firstRead;
    expect(model.setting).toEqual(CONNECTORS_ON);

    await answer({ ok: true, status: 200, body: CONNECTORS_OFF });
    await secondRead;
    expect(model.setting).toEqual(CONNECTORS_OFF);
  });

  it("says chats need a restart once a flip took, and not while its write is out or after one that failed", async () => {
    const { model, answer } = await readyHarness(CONNECTORS_OFF);
    expect(model.isRestartNeeded).toBe(false);

    const refused = model.flip(true);
    await answer({ ok: false, status: 502, body: { error: "Couldn't reach it.", code: "UNREACHABLE" } });
    await refused;
    expect(model.isRestartNeeded).toBe(false);

    const flipping = model.flip(true);
    expect(model.isRestartNeeded).toBe(false);
    await answer({ ok: true, status: 200, body: CONNECTORS_ON });
    await flipping;
    expect(model.isRestartNeeded).toBe(true);

    // Reading the setting again changes nothing about the chats that are running.
    const reading = model.load();
    await answer({ ok: true, status: 200, body: CONNECTORS_ON });
    await reading;
    expect(model.isRestartNeeded).toBe(true);
  });

  it("forgets what it said of the last flip when the section is left", async () => {
    const { model, answer } = await readyHarness(CONNECTORS_OFF);
    const refused = model.flip(true);
    await answer({ ok: false, status: 502, body: { error: "Couldn't reach it.", code: "UNREACHABLE" } });
    await refused;
    expect(model.writeError).not.toBeNull();
    const flipping = model.flip(true);
    await answer({ ok: true, status: 200, body: CONNECTORS_ON });
    await flipping;
    const failing = model.flip(false);
    await answer({ ok: false, status: 502, body: { error: "Couldn't reach it.", code: "UNREACHABLE" } });
    await failing;
    expect(model.writeError).not.toBeNull();
    expect(model.isRestartNeeded).toBe(true);

    model.forgetLastFlip();

    expect(model.writeError).toBeNull();
    expect(model.isRestartNeeded).toBe(false);
  });
});
