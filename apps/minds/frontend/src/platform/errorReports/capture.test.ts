// The two listeners that catch what no code of the page did, over an event
// target the test dispatches on.

import { describe, expect, it } from "vitest";
import { CAPTURE_LIMIT, captureUncaughtErrors } from "./capture";
import type { ReportedFailure } from "./thrown";

function errorEvent(members: Record<string, unknown>): Event {
  return Object.assign(new Event("error", { cancelable: true }), members);
}

function rejectionEvent(reason: unknown): Event {
  return Object.assign(new Event("unhandledrejection", { cancelable: true }), {
    reason,
  });
}

describe("captureUncaughtErrors", () => {
  it("hands on an exception no code caught", () => {
    const target = new EventTarget();
    const caught: ReportedFailure[] = [];
    captureUncaughtErrors(target).deliverTo((failure) => caught.push(failure));

    const error = new TypeError("not a function");
    target.dispatchEvent(errorEvent({ error, message: "Uncaught TypeError" }));

    expect(caught).toHaveLength(1);
    expect(caught[0]).toMatchObject({
      origin: "onerror",
      type: "TypeError",
      text: "not a function",
    });
  });

  it("hands on a promise rejection nothing handled", () => {
    const target = new EventTarget();
    const caught: ReportedFailure[] = [];
    captureUncaughtErrors(target).deliverTo((failure) => caught.push(failure));

    target.dispatchEvent(rejectionEvent(new RangeError("out of range")));

    expect(caught[0]).toMatchObject({
      origin: "onunhandledrejection",
      type: "RangeError",
      text: "out of range",
    });
  });

  it("reads an error event that carries no error from where it says the failure was", () => {
    const target = new EventTarget();
    const caught: ReportedFailure[] = [];
    captureUncaughtErrors(target).deliverTo((failure) => caught.push(failure));

    target.dispatchEvent(
      errorEvent({
        error: null,
        message: "Script error.",
        filename: "https://other.example/script.js",
        lineno: 7,
        colno: 9,
      }),
    );

    expect(caught[0].text).toBe("Script error.");
    expect(caught[0].stack).toContain("https://other.example/script.js:7:9");
  });

  it("passes over an error event that says nothing of a failure", () => {
    const target = new EventTarget();
    const caught: ReportedFailure[] = [];
    captureUncaughtErrors(target).deliverTo((failure) => caught.push(failure));

    // What an element's failed load would be, had it reached the window.
    target.dispatchEvent(new Event("error"));

    expect(caught).toEqual([]);
  });

  it("keeps what it caught before anything listened, up to its limit, in order", () => {
    const target = new EventTarget();
    const capture = captureUncaughtErrors(target);
    for (let index = 0; index < CAPTURE_LIMIT + 3; index++)
      target.dispatchEvent(rejectionEvent(new Error(`early ${index}`)));

    const caught: ReportedFailure[] = [];
    capture.deliverTo((failure) => caught.push(failure));
    target.dispatchEvent(rejectionEvent(new Error("late")));

    expect(caught.map((failure) => failure.text)).toEqual([
      ...Array.from({ length: CAPTURE_LIMIT }, (_, index) => `early ${index}`),
      "late",
    ]);
  });

  it("leaves the event as it was, for the browser to log", () => {
    const target = new EventTarget();
    captureUncaughtErrors(target).deliverTo(() => undefined);
    const event = errorEvent({ error: new Error("logged") });

    target.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(false);
  });

  it("never lets what it hands a failure to throw into the page", () => {
    const target = new EventTarget();
    captureUncaughtErrors(target).deliverTo(() => {
      throw new Error("the sink failed");
    });

    expect(() =>
      target.dispatchEvent(rejectionEvent(new Error("caught"))),
    ).not.toThrow();
  });
});
