import { describe, expect, it } from "vitest";
import { ProgressDisplay } from "../../../models/progress";
import { readingAtStepStart } from "./stepEstimate";
import type { StepEstimate } from "./stepEstimate";

type Step = "checking" | "claiming" | "waiting" | "done";

const NOW_MS = Date.parse("2026-11-27T12:00:00Z");
const ESTIMATE: StepEstimate<Step> = {
  // Fifty seconds in all, so a second is two percent.
  plan: [
    ["checking", 5],
    ["claiming", 15],
    ["waiting", 30],
  ],
  now: () => NOW_MS,
};

describe("the estimate of an operation nothing measures", () => {
  it("stands at the share of the steps before the one that begins, and moves at that step's pace towards most of its share", () => {
    expect(readingAtStepStart(ESTIMATE, "checking")?.progress).toMatchObject({
      percent: 0,
      percent_cap: 8,
      percent_per_second: 1.6,
    });
    expect(readingAtStepStart(ESTIMATE, "claiming")?.progress).toMatchObject({
      percent: 10,
      percent_cap: 34,
      percent_per_second: 1.6,
    });
    expect(readingAtStepStart(ESTIMATE, "waiting")?.progress).toMatchObject({
      percent: 40,
      percent_cap: 88,
      percent_per_second: 1.6,
    });
  });

  it("is taken at the time the step begins, and says no remaining time", () => {
    const reading = readingAtStepStart(ESTIMATE, "claiming");

    expect(reading?.readAtMs).toBe(NOW_MS);
    expect(reading?.progress.remaining_text).toBe("");
    expect(reading?.progress.is_over_a_minute_left).toBe(false);
  });

  it("is none for a step the plan does not list, which is the one an operation ends on", () => {
    expect(readingAtStepStart(ESTIMATE, "done")).toBeNull();
  });

  it("holds where a step begins when the plan gives that step no time, and is none for a plan of no time at all", () => {
    const instant: StepEstimate<Step> = {
      plan: [
        ["checking", 0],
        ["claiming", 20],
      ],
      now: () => NOW_MS,
    };
    const reading = readingAtStepStart(instant, "checking");
    if (reading === null) throw new Error("the plan lists the step");
    expect(reading.progress).toMatchObject({
      percent: 0,
      percent_cap: 0,
      percent_per_second: 4,
    });
    const display = new ProgressDisplay();
    display.apply(reading.progress, reading.readAtMs);
    expect(display.percentAt(NOW_MS + 5_000, false)).toBe(0);

    const timeless: StepEstimate<Step> = {
      plan: [["checking", 0]],
      now: () => NOW_MS,
    };
    expect(readingAtStepStart(timeless, "checking")).toBeNull();
  });

  it("says how a step that runs long keeps moving, and nothing of it for a step the plan gives no time", () => {
    expect(readingAtStepStart(ESTIMATE, "claiming")?.progress.overrun).toEqual({
      expected_seconds: 15,
      percent_limit: 39.7,
    });
    const instant: StepEstimate<Step> = {
      plan: [
        ["checking", 0],
        ["claiming", 20],
      ],
      now: () => NOW_MS,
    };
    expect(
      readingAtStepStart(instant, "checking")?.progress.overrun,
    ).toBeUndefined();
  });

  it("draws a bar that moves through the step, and slows short of the step's end while the step runs long", () => {
    const display = new ProgressDisplay();
    const reading = readingAtStepStart(ESTIMATE, "claiming");
    if (reading === null) throw new Error("the plan lists the step");
    display.apply(reading.progress, reading.readAtMs);

    expect(display.percentAt(NOW_MS, false)).toBe(10);
    expect(display.percentAt(NOW_MS + 5_000, false)).toBeCloseTo(18);
    expect(display.percentAt(NOW_MS + 15_000, false)).toBeCloseTo(34);
    // Half of what is left of the step's share for each further fifteen
    // seconds: the step ends at 40, and the bar never reads more than 39.7.
    expect(display.percentAt(NOW_MS + 30_000, false)).toBeCloseTo(36.85);
    expect(display.percentAt(NOW_MS + 60_000, false)).toBeCloseTo(38.9875);
    expect(display.percentAt(NOW_MS + 3_600_000, false)).toBeCloseTo(39.7);
    expect(display.percentAt(NOW_MS + 3_600_000, false)).toBeLessThan(40);
    expect(display.percentAt(NOW_MS + 61_000, true)).toBe(100);
  });
});
