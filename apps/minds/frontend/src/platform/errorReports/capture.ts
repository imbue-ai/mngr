// Catching what no code of the page did: an exception that nothing caught,
// and a promise rejection that nothing handled. A failure is read into what a
// report says of it the moment it is caught, and waits here until something
// takes it.

import { readThrown } from "./thrown";
import type { ReportedFailure } from "./thrown";

/** How many failures wait for something to take them. The first are kept:
 * what failed first is what the later ones most often follow from. */
export const CAPTURE_LIMIT = 10;

export interface ErrorCapture {
  /** Hand `sink` every failure that waited, in the order it was caught, and
   * each one caught from now on. */
  deliverTo(sink: (failure: ReportedFailure) => void): void;
}

/** What the window's `error` event holds of a failure. */
interface ErrorEventMembers {
  readonly error?: unknown;
  readonly message?: unknown;
  readonly filename?: unknown;
  readonly lineno?: unknown;
  readonly colno?: unknown;
}

function failureOfErrorEvent(event: ErrorEventMembers): ReportedFailure | null {
  if (event.error !== undefined && event.error !== null)
    return readThrown(event.error, "onerror");
  // An event with no message is no script's failure.
  if (typeof event.message !== "string" || event.message === "") return null;
  return readThrown(undefined, "onerror", {
    message: event.message,
    filename: typeof event.filename === "string" ? event.filename : "",
    line: typeof event.lineno === "number" ? event.lineno : 0,
    column: typeof event.colno === "number" ? event.colno : 0,
  });
}

/** Listen on `target` (the page's window) for both kinds of failure. The
 * listeners leave each event as it was, so the browser logs the failure as
 * it does on a page that reports nothing. */
export function captureUncaughtErrors(
  target: Pick<EventTarget, "addEventListener">,
): ErrorCapture {
  const waiting: ReportedFailure[] = [];
  let sink: ((failure: ReportedFailure) => void) | null = null;

  function take(read: () => ReportedFailure | null): void {
    try {
      const failure = read();
      if (failure === null) return;
      if (sink !== null) sink(failure);
      else if (waiting.length < CAPTURE_LIMIT) waiting.push(failure);
    } catch {
      // Reporting never changes what the page does.
    }
  }

  target.addEventListener("error", (event) =>
    take(() => failureOfErrorEvent(event as ErrorEventMembers)),
  );
  target.addEventListener("unhandledrejection", (event) =>
    take(() =>
      readThrown(
        (event as { readonly reason?: unknown }).reason,
        "onunhandledrejection",
      ),
    ),
  );

  return {
    deliverTo(taker) {
      sink = taker;
      for (const failure of waiting.splice(0)) take(() => failure);
    },
  };
}
