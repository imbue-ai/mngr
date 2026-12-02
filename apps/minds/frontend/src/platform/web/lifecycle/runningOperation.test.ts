import { afterEach, describe, expect, it, vi } from "vitest";
import { runOperation } from "./runningOperation";

afterEach(() => {
  vi.restoreAllMocks();
});

describe("an operation the tab runs", () => {
  it("settles its result, and tells its other listeners, when a listener throws on a step", async () => {
    const logged = vi
      .spyOn(console, "error")
      .mockImplementation(() => undefined);
    const steps: string[] = [];
    const operation = runOperation<"running" | "done", null>(
      "operation-1",
      "running",
      () => Promise.resolve({ ok: true, status: 200, body: null }),
      () => "done",
    );
    operation.subscribe((progress) => {
      if (progress.step === "done") throw new Error("the page broke");
    });
    operation.subscribe((progress) => steps.push(progress.step));

    expect(await operation.result).toEqual({
      ok: true,
      status: 200,
      body: null,
    });
    expect(steps).toEqual(["running", "done"]);
    expect(logged).toHaveBeenCalledTimes(1);
  });

  it("says nothing of how far along it is when it was given no estimate", async () => {
    const operation = runOperation<"running" | "done", null>(
      "operation-2",
      "running",
      () => Promise.resolve({ ok: true, status: 200, body: null }),
      () => "done",
    );
    const readings: unknown[] = [];
    operation.subscribe((progress) => readings.push(progress.weighted));

    await operation.result;

    expect(readings).toEqual([null, null]);
  });

  it("estimates how far along it is as each step begins, and keeps the last estimate on the step it ends on", async () => {
    let nowMs = 1_000;
    const operation = runOperation<"checking" | "waiting" | "done", null>(
      "operation-3",
      "checking",
      async (report) => {
        nowMs = 6_000;
        report("waiting");
        return { ok: true, status: 200, body: null };
      },
      () => "done",
      {
        plan: [
          ["checking", 5],
          ["waiting", 15],
        ],
        now: () => nowMs,
      },
    );
    const readings: [string, number | null, number | null][] = [];
    operation.subscribe((progress) =>
      readings.push([
        progress.step,
        progress.weighted?.progress.percent ?? null,
        progress.weighted?.readAtMs ?? null,
      ]),
    );

    await operation.result;

    // A listener is told where the operation stands when it subscribes, which
    // is already past the first step here.
    expect(readings).toEqual([
      ["waiting", 25, 6_000],
      ["done", 25, 6_000],
    ]);
  });
});
