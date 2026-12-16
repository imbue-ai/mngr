// The page's error reporting put together: a failure the window raises
// reaches Sentry when the platform says it may, waits for an answer nobody
// has given yet, and the probe.

import { describe, expect, it } from "vitest";
import { FakeClock, until } from "../web/fakeConnector.testing";
import { captureUncaughtErrors } from "./capture";
import type { PlatformErrorReports, ReportingAnswer } from "./platform";
import { ReportingProbeError, startErrorReports } from "./start";

const ORIGIN = "https://studio.example";
const SEND: ReportingAnswer = {
  kind: "SEND",
  destination: {
    dsn: "https://publickey@ingest.example/42",
    environment: "development",
    release: "minds-web@deploy-9",
    client: "web",
    userId: "cd".repeat(16),
    tags: {},
  },
};

function page(reports: Partial<PlatformErrorReports> = {}) {
  const clock = new FakeClock();
  const target = new EventTarget();
  // The listeners are on the window before the reporting is started.
  const capture = captureUncaughtErrors(target);
  const bodies: string[] = [];
  const raised: (() => void)[] = [];
  const start = (): void =>
    startErrorReports(
      { ask: async () => SEND, probeMarker: () => null, ...reports },
      capture,
      {
        origin: ORIGIN,
        userAgent: "Test/1.0",
        fetch: async (_input, init) => {
          bodies.push(String(init?.body ?? ""));
          return new Response("{}");
        },
        now: clock.now,
        schedule: clock.schedule,
        resolveFrames: () => Promise.resolve(),
        raiseUncaught: (raise) => raised.push(raise),
      },
    );
  const fail = (
    message: string,
    script = `${ORIGIN}/web/assets/index.web-abc.js`,
  ): void => {
    const error = new Error(message);
    error.stack = `Error: ${message}\n    at open (${script}:1:900)`;
    target.dispatchEvent(
      Object.assign(new Event("error", { cancelable: true }), { error }),
    );
  };
  /** Let a report that is being sent finish. */
  const settled = async (): Promise<void> => {
    for (let turn = 0; turn < 20; turn++) await clock.advance(0);
  };
  return { bodies, raised, start, fail, settled };
}

describe("startErrorReports", () => {
  it("sends Sentry a failure the window raises, and nothing before one is raised", async () => {
    const world = page();
    world.start();
    await world.settled();
    expect(world.bodies).toEqual([]);

    world.fail("broken after start");
    await world.settled();

    expect(world.bodies).toHaveLength(1);
    expect(world.bodies[0]).toContain("broken after start");
  });

  it("takes up a failure raised before it was started", async () => {
    const world = page();
    world.fail("broken while the page started");

    world.start();
    await world.settled();

    expect(world.bodies).toHaveLength(1);
    expect(world.bodies[0]).toContain("broken while the page started");
  });

  it("sends nothing while the platform says a report may not be sent", async () => {
    const world = page({ ask: async () => ({ kind: "DROP" }) });
    world.start();

    world.fail("not reported");
    await world.settled();

    expect(world.bodies).toEqual([]);
  });

  it("has whoever never answered asked for a failure of the page's own, and sends it once they say yes", async () => {
    let askedCount = 0;
    let answered: (wasAnswered: boolean) => void = () => undefined;
    let answer: ReportingAnswer = {
      kind: "UNANSWERED",
      project: SEND.destination,
      whenAnswered: () => {
        askedCount += 1;
        return new Promise((resolve) => {
          answered = resolve;
        });
      },
    };
    const world = page({ ask: async () => answer });
    world.start();

    // No fault of the page's own code asks anybody anything.
    world.fail("an extension failed", "chrome-extension://abcdef/content.js");
    await world.settled();
    expect(askedCount).toBe(0);

    world.fail("raised the question");
    await until(() => askedCount === 1);
    expect(world.bodies).toEqual([]);

    answer = SEND;
    answered(true);
    await until(() => world.bodies.length === 1);
    expect(world.bodies[0]).toContain("raised the question");
    await world.settled();
    expect(askedCount).toBe(1);
    expect(world.bodies).toHaveLength(1);
  });

  it("raises one uncaught error for a page load that was asked for a probe, and none otherwise", () => {
    const plain = page();
    plain.start();
    expect(plain.raised).toEqual([]);

    const probed = page({ probeMarker: () => "probe-123" });
    probed.start();

    expect(probed.raised).toHaveLength(1);
    let thrown: unknown = null;
    try {
      probed.raised[0]();
    } catch (error) {
      thrown = error;
    }
    expect(thrown).toBeInstanceOf(ReportingProbeError);
    expect((thrown as Error).name).toBe("ReportingProbeError");
    expect((thrown as Error).message).toBe(
      "reporting probe error (marker=probe-123)",
    );
  });
});
