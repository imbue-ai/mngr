// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";
import { followWindowAttention } from "./readingMoments";

let visibility: DocumentVisibilityState = "visible";

/** The window's document reads as `state`, as a tab that was switched away from does. */
function becomeVisibility(state: DocumentVisibilityState): void {
  visibility = state;
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    get: () => visibility,
  });
  document.dispatchEvent(new Event("visibilitychange"));
}

function harness() {
  const readings = { count: 0, refreshAll: () => void (readings.count += 1) };
  const stop = followWindowAttention(readings);
  return { readings, stop };
}

describe("the window's moments of attention", () => {
  const stops: Array<() => void> = [];
  afterEach(() => {
    for (const stop of stops.splice(0)) stop();
    becomeVisibility("visible");
  });

  it("reads every workspace again when the window regains focus", () => {
    const { readings, stop } = harness();
    stops.push(stop);

    window.dispatchEvent(new Event("focus"));

    expect(readings.count).toBe(1);
  });

  it("reads every workspace again when the window becomes visible, and nothing when it is hidden", () => {
    const { readings, stop } = harness();
    stops.push(stop);

    becomeVisibility("hidden");
    expect(readings.count).toBe(0);
    window.dispatchEvent(new Event("focus"));
    expect(readings.count).toBe(0);

    becomeVisibility("visible");
    expect(readings.count).toBe(1);
  });

  it("stops when it is told to", () => {
    const { readings, stop } = harness();

    stop();
    window.dispatchEvent(new Event("focus"));
    becomeVisibility("visible");

    expect(readings.count).toBe(0);
  });
});
