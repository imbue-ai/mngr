// The check that a tab is behind the connector that serves it, over a fake
// connector and a clock the test moves.

import { describe, expect, it } from "vitest";
import { jsonResponse } from "../../testing";
import type { Fetcher } from "../result";
import {
  createDeployCheck,
  DEPLOY_CHECK_INTERVAL_MS,
  DEV_DEPLOY_ID,
} from "./deploy";
import { FakeClock } from "./fakeConnector.testing";

function connectorOn(deployId: () => string | null) {
  let askCount = 0;
  const fetcher: Fetcher = async (path) => {
    if (path !== "/version") throw new Error(`unexpected request: ${path}`);
    askCount += 1;
    const served = deployId();
    return served === null
      ? jsonResponse({ detail: "Bad gateway" }, 502)
      : jsonResponse({ deploy_id: served, generation_id: "" });
  };
  return { fetcher, askCount: () => askCount };
}

describe("createDeployCheck", () => {
  it("finds the page current while the connector names the deploy it was built for", async () => {
    const connector = connectorOn(() => "deploy-1");
    const check = createDeployCheck(connector.fetcher, "deploy-1");

    expect(await check.check()).toBe(false);
    expect(check.isBehind()).toBe(false);
  });

  it("finds the page behind once the connector names another deploy, and stays so", async () => {
    let served = "deploy-2";
    const connector = connectorOn(() => served);
    const check = createDeployCheck(connector.fetcher, "deploy-1");

    expect(await check.check()).toBe(true);
    served = "deploy-1";
    expect(await check.check()).toBe(true);
    // Nothing but a reload brings the page current, so it does not ask again.
    expect(connector.askCount()).toBe(1);
  });

  it("learns nothing from a connector that names no deploy or does not answer", async () => {
    for (const served of ["", null]) {
      const check = createDeployCheck(
        connectorOn(() => served).fetcher,
        "deploy-1",
      );
      expect(await check.check()).toBe(false);
    }
  });

  it("asks nothing for a build made outside a deploy", async () => {
    const connector = connectorOn(() => "deploy-2");
    const clock = new FakeClock();
    const check = createDeployCheck(connector.fetcher, DEV_DEPLOY_ID);

    check.start(clock.schedule);
    await clock.advance(DEPLOY_CHECK_INTERVAL_MS * 3);

    expect(await check.check()).toBe(false);
    expect(connector.askCount()).toBe(0);
  });

  it("asks at once and then at each interval, until the page is found behind", async () => {
    let served = "deploy-1";
    const connector = connectorOn(() => served);
    const clock = new FakeClock();
    const check = createDeployCheck(connector.fetcher, "deploy-1");
    let behindCount = 0;
    check.onBehind(() => {
      behindCount += 1;
    });

    check.start(clock.schedule);
    await clock.advance(DEPLOY_CHECK_INTERVAL_MS * 2);
    expect(connector.askCount()).toBe(3);
    expect(behindCount).toBe(0);

    served = "deploy-2";
    await clock.advance(DEPLOY_CHECK_INTERVAL_MS);
    expect(check.isBehind()).toBe(true);
    expect(behindCount).toBe(1);

    await clock.advance(DEPLOY_CHECK_INTERVAL_MS * 3);
    expect(connector.askCount()).toBe(4);
    expect(behindCount).toBe(1);
  });

  it("stops asking when it is stopped", async () => {
    const connector = connectorOn(() => "deploy-1");
    const clock = new FakeClock();
    const stop = createDeployCheck(connector.fetcher, "deploy-1").start(
      clock.schedule,
    );

    await clock.advance(0);
    stop();
    await clock.advance(DEPLOY_CHECK_INTERVAL_MS * 3);

    expect(connector.askCount()).toBe(1);
  });

  it("is behind when it is told so, and tells a listener that arrives later at once", () => {
    const check = createDeployCheck(
      connectorOn(() => "deploy-1").fetcher,
      "deploy-1",
    );
    let behindCount = 0;

    check.noteBehind();
    check.noteBehind();
    check.onBehind(() => {
      behindCount += 1;
    });

    expect(check.isBehind()).toBe(true);
    expect(behindCount).toBe(1);
  });
});
