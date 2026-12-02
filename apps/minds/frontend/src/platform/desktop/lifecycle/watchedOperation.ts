// An operation the local backend runs and the front end watches. The backend
// is asked about one only while something is subscribed to it, so leaving a
// page ends the polls and closes the stream that page caused.

import type { Operation, OperationProgress } from "../../lifecycle/operation";
import type { ClientResult } from "../../result";

type Listener<Step extends string> = (
  progress: OperationProgress<Step>,
) => void;

/** What a watcher may report about the operation it watches. */
export type ProgressChange<Step extends string> = Partial<
  Pick<
    OperationProgress<Step>,
    "step" | "logLines" | "isLogUnavailable" | "weighted"
  >
>;

export class WatchedOperation<Step extends string, Result> implements Operation<
  Step,
  Result
> {
  readonly id: string;
  readonly result: Promise<ClientResult<Result>>;

  private current: OperationProgress<Step>;
  private readonly listeners = new Set<Listener<Step>>();
  private readonly watch: (
    operation: WatchedOperation<Step, Result>,
  ) => () => void;
  private stopWatching: (() => void) | null = null;
  private settle: (result: ClientResult<Result>) => void = () => undefined;
  private hasEnded = false;

  /** `watch` starts asking the backend about the operation and reports what
   * it learns; the function it answers stops it. */
  constructor(
    id: string,
    firstStep: Step,
    watch: (operation: WatchedOperation<Step, Result>) => () => void,
  ) {
    this.id = id;
    this.watch = watch;
    this.current = {
      step: firstStep,
      earlierSteps: [],
      logLines: [],
      isLogUnavailable: false,
      weighted: null,
    };
    this.result = new Promise((resolve) => {
      this.settle = resolve;
    });
  }

  get progress(): OperationProgress<Step> {
    return this.current;
  }

  subscribe(listener: Listener<Step>): () => void {
    const isWatchDue = this.stopWatching === null && !this.hasEnded;
    // The backend's streams replay an operation's output from its start, so
    // what an earlier watch collected would be shown twice.
    if (isWatchDue)
      this.current = { ...this.current, logLines: [], isLogUnavailable: false };
    this.listeners.add(listener);
    listener(this.current);
    if (isWatchDue && this.listeners.has(listener))
      this.stopWatching = this.watch(this);
    return () => {
      if (!this.listeners.delete(listener) || this.listeners.size > 0) return;
      this.stopWatching?.();
      this.stopWatching = null;
    };
  }

  /** Take what a watcher learned, and tell every subscriber. */
  report(change: ProgressChange<Step>): void {
    const step = change.step ?? this.current.step;
    this.current = {
      ...this.current,
      ...change,
      earlierSteps:
        step === this.current.step
          ? this.current.earlierSteps
          : [...this.current.earlierSteps, this.current.step],
    };
    // A listener may unsubscribe another one from inside its call: the one
    // that left is not told.
    for (const listener of [...this.listeners])
      if (this.listeners.has(listener)) listener(this.current);
  }

  /** Settle the result, the first time the operation is seen to end. */
  end(result: ClientResult<Result>): void {
    if (this.hasEnded) return;
    this.hasEnded = true;
    this.settle(result);
  }
}

/** An operation that was over by the time the backend answered the request
 * that asked for it. */
export function endedOperation<Step extends string, Result>(
  id: string,
  lastStep: Step,
  result: ClientResult<Result>,
): Operation<Step, Result> {
  const operation = new WatchedOperation<Step, Result>(
    id,
    lastStep,
    () => () => undefined,
  );
  operation.end(result);
  return operation;
}
