// @vitest-environment jsdom

// The frame the handoff runs in, as the running app makes it: in the page,
// where nobody sees it, and gone once the handoff has had its time.

import { afterEach, describe, expect, it } from "vitest";
import {
  FakeClock,
  FakeConnector,
  OWNER_USER_ID,
} from "../fakeConnector.testing";
import { FakeGateway, SHELL_ORIGIN } from "./fakeGateway.testing";
import { createWorkspaceReach, HANDOFF_ASK_INTERVAL_MS } from "./reach";

afterEach(() => {
  document.body.replaceChildren();
});

describe("the handoff's frame in the page", () => {
  it("is hidden, loads the shell's light address, and is taken away when the owner answers", async () => {
    const clock = new FakeClock();
    const connector = new FakeConnector(clock);
    const gateway = new FakeGateway();
    const machine = connector.addMachine("garden");
    const reach = createWorkspaceReach({
      accountId: () => OWNER_USER_ID,
      connector: connector.fetcher,
      hostIdOf: async () => machine.host_id,
      fetchWorkspace: gateway.fetchWorkspace,
      schedule: clock.schedule,
      now: clock.now,
    });

    const pending = reach.ensureOwner(machine.agent_id);
    await clock.advance(0);

    const frames = document.body.querySelectorAll("iframe");
    expect(frames).toHaveLength(1);
    expect(frames[0].getAttribute("src")).toBe(
      `${SHELL_ORIGIN}/api/health?imbue_expected_user_id=${OWNER_USER_ID}`,
    );
    expect(frames[0].hidden).toBe(true);
    expect(frames[0].getAttribute("aria-hidden")).toBe("true");
    expect(frames[0].tabIndex).toBe(-1);

    gateway.session = "OWNER";
    await clock.advance(HANDOFF_ASK_INTERVAL_MS);

    expect((await pending).isOwner).toBe(true);
    expect(document.body.querySelectorAll("iframe")).toHaveLength(0);
  });
});
