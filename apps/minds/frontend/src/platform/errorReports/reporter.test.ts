// The reporter's bounds, its ask of the platform for each failure, and what
// it holds while the platform cannot say or nobody has answered, over a
// platform and a sender the test supplies and a clock the test moves.

import { describe, expect, it } from "vitest";
import { FakeClock } from "../web/fakeConnector.testing";
import type {
  ReportDestination,
  ReportProject,
  ReportingAnswer,
} from "./platform";
import {
  ASK_AGAIN_AFTER_MS,
  ASK_AGAIN_LIMIT,
  FAILURES_PER_HOUR,
  HELD_FOR_ANSWER_LIMIT,
  createErrorReporter,
} from "./reporter";
import { readThrown } from "./thrown";
import type { ReportedFailure } from "./thrown";
import type { ErrorReporter } from "./reporter";

const DESTINATION: ReportDestination = {
  dsn: "https://key@ingest.example/1",
  environment: "development",
  release: "minds-web@deploy-1",
  client: "web",
  userId: "0".repeat(32),
  tags: {},
};
const PROJECT: ReportProject = {
  dsn: DESTINATION.dsn,
  environment: DESTINATION.environment,
  release: DESTINATION.release,
};
const SEND: ReportingAnswer = { kind: "SEND", destination: DESTINATION };
const DROP: ReportingAnswer = { kind: "DROP" };
const UNKNOWN: ReportingAnswer = { kind: "UNKNOWN" };
const HOUR_MS = 60 * 60 * 1000;

function failureOf(text: string): ReportedFailure {
  return readThrown(new Error(text), "onerror");
}

interface Sent {
  failure: ReportedFailure;
  destination: ReportDestination;
}

/** The choice nobody has made yet, as a platform says so: it counts how
 * often whoever makes it was asked, and the test says what became of the
 * question. */
class Unanswered {
  askedCount = 0;
  private waiting: ((wasAnswered: boolean) => void)[] = [];
  readonly answer: ReportingAnswer = {
    kind: "UNANSWERED",
    project: PROJECT,
    whenAnswered: () => {
      this.askedCount += 1;
      return new Promise((resolve) => this.waiting.push(resolve));
    },
  };

  /** The one asked has answered (`wasAnswered`), or is no longer there. */
  settle(wasAnswered: boolean): void {
    const waiting = this.waiting;
    this.waiting = [];
    for (const resolve of waiting) resolve(wasAnswered);
  }
}

/** A reporter over a platform that answers what `answer` holds when asked,
 * and a sender that, as the real one does, asks whether the report may still
 * leave before it lets it. */
class Reporting {
  readonly clock = new FakeClock();
  readonly sent: Sent[] = [];
  answer: ReportingAnswer;
  askCount = 0;
  /** Called by the sender before it asks whether the report may still leave. */
  beforeLeaving: () => void = () => undefined;
  /** Whether the sender would make a report of a failure at all. */
  isReported: (failure: ReportedFailure) => boolean = () => true;
  /** The projects the sender was asked that of. */
  readonly tried: ReportProject[] = [];
  readonly reporter: ErrorReporter;

  constructor(initial: ReportingAnswer) {
    this.answer = initial;
    this.reporter = createErrorReporter({
      platform: {
        ask: async () => {
          this.askCount += 1;
          return this.answer;
        },
      },
      send: async (failure, destination, isStillAllowed) => {
        this.beforeLeaving();
        if (await isStillAllowed()) this.sent.push({ failure, destination });
      },
      wouldReport: async (failure, project) => {
        this.tried.push(project);
        return this.isReported(failure);
      },
      now: this.clock.now,
      schedule: this.clock.schedule,
    });
  }

  get sentTexts(): string[] {
    return this.sent.map((each) => each.failure.text);
  }
}

function reporting(initial: ReportingAnswer): Reporting {
  return new Reporting(initial);
}

describe("createErrorReporter", () => {
  it("sends a failure the platform says may be sent, to the destination it names", async () => {
    const world = reporting(SEND);
    const failure = failureOf("broken");

    world.reporter.report(failure);
    await world.clock.advance(0);

    expect(world.sent).toEqual([{ failure, destination: DESTINATION }]);
  });

  it("drops a failure the platform says may not be sent", async () => {
    const world = reporting(DROP);

    world.reporter.report(failureOf("broken"));
    await world.clock.advance(0);

    expect(world.askCount).toBe(1);
    expect(world.sent).toEqual([]);
  });

  it("sends a failure once, however often it is raised", async () => {
    const world = reporting(SEND);
    const failure = failureOf("broken");

    world.reporter.report(failure);
    world.reporter.report(failure);
    await world.clock.advance(0);
    world.reporter.report(failure);
    await world.clock.advance(0);

    expect(world.sent).toHaveLength(1);
    // The repeats are dropped before anything is asked: the one report was
    // asked about when it was made, and again before it left.
    expect(world.askCount).toBe(2);
  });

  it("sends a failure raised after a yes that an earlier no dropped", async () => {
    const world = reporting(DROP);
    const failure = failureOf("broken");

    world.reporter.report(failure);
    await world.clock.advance(0);
    world.answer = SEND;
    await world.clock.advance(0);
    expect(world.sent).toEqual([]);

    world.reporter.report(failure);
    await world.clock.advance(0);
    expect(world.sent).toHaveLength(1);
  });

  it("asks again before a report leaves, and sends nothing once the answer is no", async () => {
    const world = reporting(SEND);
    // The choice changes while the report is being made ready.
    world.beforeLeaving = () => {
      world.answer = DROP;
    };

    world.reporter.report(failureOf("made ready"));
    await world.clock.advance(0);

    expect(world.askCount).toBe(2);
    expect(world.sent).toEqual([]);
  });

  it("sends a failure raised again after a report of it was held back at the last moment", async () => {
    const world = reporting(SEND);
    const failure = failureOf("broken");
    world.beforeLeaving = () => {
      world.answer = DROP;
    };
    world.reporter.report(failure);
    await world.clock.advance(0);

    world.beforeLeaving = () => undefined;
    world.answer = SEND;
    world.reporter.report(failure);
    await world.clock.advance(0);

    expect(world.sent).toHaveLength(1);
  });

  it("takes a failure raised again while a report of it is being made ready as the same one", async () => {
    const world = reporting(SEND);
    const failure = failureOf("broken");
    world.beforeLeaving = () => world.reporter.report(failure);

    world.reporter.report(failure);
    await world.clock.advance(0);

    expect(world.sent).toHaveLength(1);
  });

  it("asks for each failure by itself", async () => {
    const world = reporting(SEND);

    world.reporter.report(failureOf("one"));
    world.reporter.report(failureOf("two"));
    await world.clock.advance(0);

    expect(world.askCount).toBe(4);
    expect(world.sent.map((each) => each.failure.text)).toEqual(["one", "two"]);
  });

  it("considers no more failures in an hour than its limit, and asks nothing for the rest", async () => {
    const world = reporting(SEND);

    for (let index = 0; index < FAILURES_PER_HOUR + 5; index++)
      world.reporter.report(failureOf(`failure ${index}`));
    await world.clock.advance(0);

    expect(world.askCount).toBe(2 * FAILURES_PER_HOUR);
    expect(world.sent).toHaveLength(FAILURES_PER_HOUR);

    await world.clock.advance(HOUR_MS);
    world.reporter.report(failureOf("an hour later"));
    await world.clock.advance(0);
    expect(world.sent).toHaveLength(FAILURES_PER_HOUR + 1);
  });

  it("counts a failure that was dropped against the hour's limit", async () => {
    const world = reporting(DROP);

    for (let index = 0; index < FAILURES_PER_HOUR; index++)
      world.reporter.report(failureOf(`failure ${index}`));
    await world.clock.advance(0);
    world.answer = SEND;
    world.reporter.report(failureOf("one more"));
    await world.clock.advance(0);

    expect(world.askCount).toBe(FAILURES_PER_HOUR);
    expect(world.sent).toEqual([]);
  });

  it("holds a failure while the platform cannot say, and sends it once the platform says yes", async () => {
    const world = reporting(UNKNOWN);

    world.reporter.report(failureOf("held"));
    await world.clock.advance(0);
    expect(world.sent).toEqual([]);

    await world.clock.advance(ASK_AGAIN_AFTER_MS - 1);
    expect(world.askCount).toBe(1);
    world.answer = SEND;
    await world.clock.advance(1);

    expect(world.askCount).toBe(3);
    expect(world.sent.map((each) => each.failure.text)).toEqual(["held"]);
  });

  it("drops a held failure the platform says no to", async () => {
    const world = reporting(UNKNOWN);

    world.reporter.report(failureOf("held"));
    await world.clock.advance(0);
    world.answer = DROP;
    await world.clock.advance(ASK_AGAIN_AFTER_MS);
    world.answer = SEND;
    await world.clock.advance(ASK_AGAIN_AFTER_MS * 5);

    expect(world.askCount).toBe(2);
    expect(world.sent).toEqual([]);
  });

  it("gives a held failure up after its limit of asks", async () => {
    const world = reporting(UNKNOWN);

    world.reporter.report(failureOf("held"));
    await world.clock.advance(ASK_AGAIN_AFTER_MS * (ASK_AGAIN_LIMIT + 5));

    expect(world.askCount).toBe(1 + ASK_AGAIN_LIMIT);
    expect(world.clock.pendingWaitCount).toBe(0);
    world.answer = SEND;
    await world.clock.advance(ASK_AGAIN_AFTER_MS * 5);
    expect(world.sent).toEqual([]);
  });

  it("holds a failure while nobody has answered, has them asked, and sends it once they say yes", async () => {
    const unanswered = new Unanswered();
    const world = reporting(unanswered.answer);
    const failure = failureOf("raised the question");

    world.reporter.report(failure);
    await world.clock.advance(0);
    expect(unanswered.askedCount).toBe(1);
    expect(world.tried).toEqual([PROJECT]);
    expect(world.sent).toEqual([]);

    world.answer = SEND;
    unanswered.settle(true);
    await world.clock.advance(0);

    expect(world.sent).toEqual([{ failure, destination: DESTINATION }]);
  });

  it("holds the failures raised while the question is open, and sends each on a yes", async () => {
    const unanswered = new Unanswered();
    const world = reporting(unanswered.answer);

    const second = failureOf("second");

    world.reporter.report(failureOf("first"));
    await world.clock.advance(0);
    // Raised twice, it is one failure.
    world.reporter.report(second);
    world.reporter.report(second);
    await world.clock.advance(0);
    world.answer = SEND;
    unanswered.settle(true);
    await world.clock.advance(0);

    expect(world.sentTexts).toEqual(["first", "second"]);
  });

  it("drops what it held once the answer is no, and sends the same failure raised after a later yes", async () => {
    const unanswered = new Unanswered();
    const world = reporting(unanswered.answer);
    const failure = failureOf("held");

    world.reporter.report(failure);
    await world.clock.advance(0);
    world.answer = DROP;
    unanswered.settle(true);
    await world.clock.advance(0);
    world.answer = SEND;
    await world.clock.advance(0);
    expect(world.sent).toEqual([]);

    world.reporter.report(failure);
    await world.clock.advance(0);
    expect(world.sent).toHaveLength(1);
  });

  it("drops what it held when nobody is left to answer", async () => {
    const unanswered = new Unanswered();
    const world = reporting(unanswered.answer);

    world.reporter.report(failureOf("held"));
    await world.clock.advance(0);
    // Whoever is there now has said yes, which is not the answer waited on.
    world.answer = SEND;
    unanswered.settle(false);
    await world.clock.advance(0);

    expect(world.sent).toEqual([]);
  });

  it("asks nobody about a failure no report would be made of", async () => {
    const unanswered = new Unanswered();
    const world = reporting(unanswered.answer);
    world.isReported = (failure) => failure.text !== "an extension's";

    world.reporter.report(failureOf("an extension's"));
    await world.clock.advance(0);
    expect(unanswered.askedCount).toBe(0);

    world.reporter.report(failureOf("the page's own"));
    await world.clock.advance(0);
    world.answer = SEND;
    unanswered.settle(true);
    await world.clock.advance(0);

    expect(unanswered.askedCount).toBe(1);
    expect(world.sentTexts).toEqual(["the page's own"]);
  });

  it("holds no more than its limit for an answer, and keeps the earliest", async () => {
    const unanswered = new Unanswered();
    const world = reporting(unanswered.answer);
    const earlier = HELD_FOR_ANSWER_LIMIT - 4;

    for (let index = 0; index < earlier; index++)
      world.reporter.report(failureOf(`failure ${index}`));
    await world.clock.advance(HOUR_MS);
    for (let index = earlier; index < HELD_FOR_ANSWER_LIMIT + 3; index++)
      world.reporter.report(failureOf(`failure ${index}`));
    await world.clock.advance(0);
    world.answer = SEND;
    unanswered.settle(true);
    await world.clock.advance(0);

    expect(world.sentTexts).toEqual(
      Array.from(
        { length: HELD_FOR_ANSWER_LIMIT },
        (_, index) => `failure ${index}`,
      ),
    );
  });

  it("drops a failure it held when the answer it waited for still stands open", async () => {
    const unanswered = new Unanswered();
    const world = reporting(unanswered.answer);

    world.reporter.report(failureOf("held"));
    await world.clock.advance(0);
    unanswered.settle(true);
    await world.clock.advance(0);

    expect(unanswered.askedCount).toBe(1);
    world.answer = SEND;
    await world.clock.advance(0);
    expect(world.sent).toEqual([]);
  });

  it("never throws, whatever the platform and the sender do", async () => {
    const clock = new FakeClock();
    const wouldReport = (): Promise<boolean> => Promise.resolve(true);
    const rejecting = createErrorReporter({
      platform: { ask: () => Promise.reject(new Error("no answer")) },
      send: () => undefined,
      wouldReport,
      now: clock.now,
      schedule: clock.schedule,
    });
    const throwing = createErrorReporter({
      platform: { ask: async () => SEND },
      send: () => {
        throw new Error("the sender failed");
      },
      wouldReport,
      now: clock.now,
      schedule: clock.schedule,
    });

    expect(() => rejecting.report(failureOf("one"))).not.toThrow();
    expect(() => throwing.report(failureOf("two"))).not.toThrow();
    await clock.advance(0);
    // A platform that rejects is one that could not say.
    expect(clock.pendingWaitCount).toBe(1);
  });

  it("drops a failure when it cannot be told whether a report would be made, or whether anybody answered", async () => {
    const sent: string[] = [];
    const clock = new FakeClock();
    const reporterOver = (
      whenAnswered: () => Promise<boolean>,
      wouldReport: () => Promise<boolean>,
    ): ErrorReporter => {
      let isAnswered = false;
      return createErrorReporter({
        platform: {
          ask: async () => {
            if (isAnswered) return SEND;
            isAnswered = true;
            return { kind: "UNANSWERED", project: PROJECT, whenAnswered };
          },
        },
        send: (failure) => void sent.push(failure.text),
        wouldReport,
        now: clock.now,
        schedule: clock.schedule,
      });
    };

    reporterOver(
      () => Promise.resolve(true),
      () => Promise.reject(new Error("no sender")),
    ).report(failureOf("not tried"));
    reporterOver(
      () => Promise.reject(new Error("nobody to ask")),
      () => Promise.resolve(true),
    ).report(failureOf("not asked"));
    await clock.advance(0);

    expect(sent).toEqual([]);
  });
});
