// The page's side of resolving a report's frames: what it asks the worker,
// and what it does to an event with what the worker answers.

import type { Event as SentryEvent } from "@sentry/browser";
import { describe, expect, it } from "vitest";
import { FakeClock } from "../web/fakeConnector.testing";
import { RESOLVE_TIMEOUT_MS, createFrameResolver } from "./frameResolver";
import type { FrameWorker } from "./frameResolver";
import { resolveStack } from "./frames";
import type { FramesRequest } from "./frames";
import { PAGE_ORIGIN, SCRIPT_URL, scriptMap } from "./frames.testing";

const map = scriptMap();

/** A worker that answers as the real one does, in the test's own process. */
class AnsweringWorker implements FrameWorker {
  onmessage: FrameWorker["onmessage"] = null;
  onerror: FrameWorker["onerror"] = null;
  readonly asked: FramesRequest[] = [];
  isSilent = false;

  postMessage(request: FramesRequest): void {
    this.asked.push(request);
    if (this.isSilent) return;
    const stacks = request.stacks.map((stack) =>
      resolveStack((script) => (script === SCRIPT_URL ? map : null), stack),
    );
    queueMicrotask(() =>
      this.onmessage?.({ data: { id: request.id, stacks } }),
    );
  }
}

function resolving(worker: AnsweringWorker | (() => FrameWorker)) {
  const clock = new FakeClock();
  let madeCount = 0;
  const resolveFrames = createFrameResolver({
    origin: PAGE_ORIGIN,
    createWorker: () => {
      madeCount += 1;
      return typeof worker === "function" ? worker() : worker;
    },
    schedule: clock.schedule,
  });
  return { clock, resolveFrames, madeCount: () => madeCount };
}

function frame(filename: string, colno: number, name = "Ck") {
  return { filename, function: name, lineno: 1, colno, in_app: true };
}

/** An event whose one stack runs from the dependency to where it threw. */
function eventOf(...stacks: ReturnType<typeof frame>[][]): SentryEvent {
  return {
    exception: {
      values: stacks.map((frames) => ({
        type: "Error",
        value: "broken",
        stacktrace: { frames },
      })),
    },
  };
}

const OWN_STACK = (): ReturnType<typeof frame>[] => [
  frame(SCRIPT_URL, 81),
  frame(SCRIPT_URL, 41),
  frame(SCRIPT_URL, 11),
];

describe("createFrameResolver", () => {
  it("replaces each frame of the page's own script with what its source map says", async () => {
    const { resolveFrames } = resolving(new AnsweringWorker());
    const event = eventOf(OWN_STACK());

    await resolveFrames(event);

    expect(event.exception?.values?.[0].stacktrace?.frames).toEqual([
      {
        module: "node_modules/mithril/render/render.js",
        lineno: 5,
        colno: 1,
        in_app: false,
        pre_context: ["short", "x".repeat(200), "short", "short"],
        context_line: "the call",
        post_context: ["after"],
      },
      {
        module: "src/index.ts",
        function: "main",
        lineno: 3,
        colno: 3,
        in_app: true,
        pre_context: ["index line 1", "index line 2"],
        context_line: "index line 3",
        post_context: [4, 5, 6, 7, 8].map((line) => `index line ${line}`),
      },
      {
        module: "src/models/load.ts",
        function: "loadEverything",
        lineno: 12,
        colno: 5,
        in_app: true,
        pre_context: [7, 8, 9, 10, 11].map((line) => `load line ${line}`),
        context_line: "load line 12",
        post_context: [13, 14, 15, 16, 17].map((line) => `load line ${line}`),
      },
    ]);
  });

  it("leaves a frame that is not a script of the page's own, and one its map says nothing of", async () => {
    const worker = new AnsweringWorker();
    const { resolveFrames } = resolving(worker);
    const foreign = frame("chrome-extension://abcdef/content.js", 7);
    const page = frame(`${PAGE_ORIGIN}/web/account/user-1/`, 3);
    const unmapped = frame(`${PAGE_ORIGIN}/web/assets/other.js`, 5);
    const event = eventOf([foreign, page, unmapped, frame(SCRIPT_URL, 11)]);

    await resolveFrames(event);

    const frames = event.exception?.values?.[0].stacktrace?.frames ?? [];
    expect(frames.slice(0, 3)).toEqual([foreign, page, unmapped]);
    expect(frames[3]).toMatchObject({ module: "src/models/load.ts" });
    // Only a script of the page's own is asked about.
    expect(worker.asked[0].stacks).toEqual([
      [
        null,
        null,
        { script: `${PAGE_ORIGIN}/web/assets/other.js`, line: 1, column: 5 },
        { script: SCRIPT_URL, line: 1, column: 11 },
      ],
    ]);
  });

  it("resolves the stack of every failure an event holds", async () => {
    const { resolveFrames } = resolving(new AnsweringWorker());
    const event = eventOf([frame(SCRIPT_URL, 11)], [frame(SCRIPT_URL, 41)]);

    await resolveFrames(event);

    expect(
      event.exception?.values?.map(
        (value) => value.stacktrace?.frames?.[0].module,
      ),
    ).toEqual(["src/models/load.ts", "src/index.ts"]);
  });

  it("makes no worker for an event with no frame of the page's own script", async () => {
    const { resolveFrames, madeCount } = resolving(new AnsweringWorker());

    await resolveFrames(
      eventOf([frame("chrome-extension://abcdef/content.js", 7)]),
    );
    await resolveFrames({ message: "no exception" });

    expect(madeCount()).toBe(0);
  });

  it("makes one worker, and asks it about each event by itself", async () => {
    const worker = new AnsweringWorker();
    const { resolveFrames, madeCount } = resolving(worker);

    await Promise.all([
      resolveFrames(eventOf(OWN_STACK())),
      resolveFrames(eventOf([frame(SCRIPT_URL, 11)])),
    ]);

    expect(madeCount()).toBe(1);
    expect(new Set(worker.asked.map((request) => request.id)).size).toBe(2);
  });

  it("leaves an event's frames as they were when the worker does not answer in time", async () => {
    const worker = new AnsweringWorker();
    worker.isSilent = true;
    const { clock, resolveFrames } = resolving(worker);
    const event = eventOf(OWN_STACK());
    let isSettled = false;

    const resolved = resolveFrames(event).then(() => {
      isSettled = true;
    });
    await clock.advance(RESOLVE_TIMEOUT_MS - 1);
    expect(isSettled).toBe(false);
    await clock.advance(1);
    await resolved;

    expect(event.exception?.values?.[0].stacktrace?.frames).toEqual(
      OWN_STACK(),
    );
  });

  it("leaves every event's frames as they were once the worker has failed, and makes no other", async () => {
    const worker = new AnsweringWorker();
    worker.isSilent = true;
    const { resolveFrames, madeCount } = resolving(worker);
    const first = eventOf(OWN_STACK());
    const second = eventOf(OWN_STACK());

    const resolved = resolveFrames(first);
    worker.onerror?.(new Error("the worker's script did not load"));
    await resolved;
    await resolveFrames(second);

    expect(first.exception?.values?.[0].stacktrace?.frames).toEqual(
      OWN_STACK(),
    );
    expect(second.exception?.values?.[0].stacktrace?.frames).toEqual(
      OWN_STACK(),
    );
    expect(madeCount()).toBe(1);
  });

  it("leaves an event's frames as they were when no worker can be made", async () => {
    const { resolveFrames, madeCount } = resolving(() => {
      throw new Error("workers are not allowed here");
    });
    const event = eventOf(OWN_STACK());

    await resolveFrames(event);
    await resolveFrames(event);

    expect(event.exception?.values?.[0].stacktrace?.frames).toEqual(
      OWN_STACK(),
    );
    expect(madeCount()).toBe(1);
  });
});
