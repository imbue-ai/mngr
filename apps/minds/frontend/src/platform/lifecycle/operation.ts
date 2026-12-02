// Something a client does to a workspace that takes time: a create, a start,
// a stop, a restart, a destroy, a recovery. Every one of them is this shape,
// whichever way the platform carries it out.

import type { OperationProgress as WeightedProgress } from "../../models/progress";
import type { ClientResult } from "../result";

export interface Operation<Step extends string, Result> {
  /** Stable across a reload, so a page can find the operation again. */
  readonly id: string;
  /** The steps so far and the one under way, with log lines where the client
   * has any. The listener is called at once with the progress so far, and
   * again each time it changes, until the function this answers is called. */
  subscribe(listener: (progress: OperationProgress<Step>) => void): () => void;
  /** Settles when the operation ends, and never rejects. A failure is a
   * request the operation needed that was refused or went unanswered; an
   * operation that ran and reports how it ended answers that as its body.
   *
   * A client need not keep track of an operation nobody is subscribed to, so
   * a caller subscribes before it waits on this (`operationEnd` does both). */
  readonly result: Promise<ClientResult<Result>>;
}

export interface OperationProgress<Step extends string> {
  /** The step under way, or the one the operation ended on. */
  readonly step: Step;
  /** The steps the client reported before it, oldest first. */
  readonly earlierSteps: readonly Step[];
  /** The lines of the operation's output so far, oldest first: joined by
   * newlines they are its text. Empty on a client that has none. A client
   * may hand out one array that grows, so a caller that wants the lines as
   * they stood copies them. */
  readonly logLines: readonly string[];
  /** Whether the client's source of those lines failed before it delivered one. */
  readonly isLogUnavailable: boolean;
  /** How much of the work is done, on a client that measures it. Null on one
   * that does not, and until its first reading. */
  readonly weighted: WeightedReading | null;
}

/** One reading of how much of an operation's work is done. */
export interface WeightedReading {
  readonly progress: WeightedProgress;
  /** When the client took the reading, in milliseconds since the epoch: a
   * display that moves between readings counts from it. */
  readonly readAtMs: number;
}

/** How a client waits before its next check on an operation. */
export type Schedule = (callback: () => void, delayMs: number) => void;

/** The platform's own timers, read when a wait starts so that a test's fake
 * timers are the ones used. */
export const browserSchedule: Schedule = (callback, delayMs) => {
  setTimeout(callback, delayMs);
};

/** What a caller may hand a method that starts or finds an operation. */
export interface OperationOptions {
  /** The caller's own scheduler, so that whatever drives the caller's waits
   * drives the operation's too. A client uses its platform's timers without one. */
  schedule?: Schedule;
}

/** What a method that starts an operation answers: the operation once the
 * client has it under way, or the refusal to begin it. */
export type StartedOperation<Step extends string, Result> = Promise<
  ClientResult<Operation<Step, Result>>
>;

/** How many checks in a row a client lets go unanswered before it stops
 * following an operation: a check that can never be answered would otherwise
 * leave the operation shown as running for good. */
export const MAX_CONSECUTIVE_POLL_FAILURES = 150;

/** The result of an operation nothing else is subscribed to. */
export async function operationEnd<Step extends string, Result>(
  operation: Operation<Step, Result>,
): Promise<ClientResult<Result>> {
  const unsubscribe = operation.subscribe(() => undefined);
  const result = await operation.result;
  unsubscribe();
  return result;
}
