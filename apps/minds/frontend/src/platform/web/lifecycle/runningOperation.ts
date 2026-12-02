// An operation the tab itself carries out. Nothing else runs it: the tab
// sends each request and waits between its checks, so the operation goes on
// whether or not a page is subscribed, and ends with the tab.

import type {
  Operation,
  OperationProgress,
  Schedule,
} from "../../lifecycle/operation";
import { TextResponseBody } from "../../result";
import type { ClientResult } from "../../result";
import { readingAtStepStart } from "./stepEstimate";
import type { StepEstimate } from "./stepEstimate";

type Listener<Step extends string> = (
  progress: OperationProgress<Step>,
) => void;

/** A wait on `schedule`. */
export function waitOn(schedule: Schedule, delayMs: number): Promise<void> {
  return new Promise((resolve) => schedule(resolve, delayMs));
}

class RunningOperation<Step extends string, Result> implements Operation<
  Step,
  Result
> {
  readonly id: string;
  readonly result: Promise<ClientResult<Result>>;

  private current: OperationProgress<Step>;
  private readonly listeners = new Set<Listener<Step>>();
  private settle: (result: ClientResult<Result>) => void = () => undefined;

  constructor(
    id: string,
    firstStep: Step,
    private readonly estimate: StepEstimate<Step> | null,
  ) {
    this.id = id;
    this.current = {
      step: firstStep,
      earlierSteps: [],
      // The web has no log of an operation: its steps are all it reports.
      logLines: [],
      isLogUnavailable: false,
      weighted: this.readingAt(firstStep),
    };
    this.result = new Promise((resolve) => {
      this.settle = resolve;
    });
  }

  subscribe(listener: Listener<Step>): () => void {
    this.listeners.add(listener);
    listener(this.current);
    return () => {
      this.listeners.delete(listener);
    };
  }

  /** Nothing measures an operation the tab runs: where it was given how
   * long its steps usually take, it estimates from that. */
  private readingAt(step: Step): OperationProgress<Step>["weighted"] {
    return this.estimate === null
      ? null
      : readingAtStepStart(this.estimate, step);
  }

  report(step: Step): void {
    if (step === this.current.step) return;
    this.current = {
      ...this.current,
      step,
      earlierSteps: [...this.current.earlierSteps, this.current.step],
      // The step an operation ends on is no step of its plan, and leaves
      // the last reading standing.
      weighted: this.readingAt(step) ?? this.current.weighted,
    };
    // A listener may unsubscribe another one from inside its call: the one
    // that left is not told. One that throws must not stop the operation,
    // whose result settles whatever a page does with a step.
    for (const listener of [...this.listeners]) {
      if (!this.listeners.has(listener)) continue;
      try {
        listener(this.current);
      } catch (thrown) {
        console.error(
          `A listener of the operation ${this.id} threw on the step ${step}`,
          thrown,
        );
      }
    }
  }

  end(result: ClientResult<Result>): void {
    this.settle(result);
  }
}

/** Start `run` and answer the operation that follows it. `run` reports each
 * step as it begins one, and answers how the operation ended; `lastStepOf`
 * names the step that end is shown as. With `estimate` the operation also
 * says how far along it reads, for a page that draws a bar. */
export function runOperation<Step extends string, Result>(
  id: string,
  firstStep: Step,
  run: (report: (step: Step) => void) => Promise<ClientResult<Result>>,
  lastStepOf: (result: ClientResult<Result>) => Step,
  estimate: StepEstimate<Step> | null = null,
): Operation<Step, Result> {
  const operation = new RunningOperation<Step, Result>(id, firstStep, estimate);
  const finish = (result: ClientResult<Result>): void => {
    operation.report(lastStepOf(result));
    operation.end(result);
  };
  run((step) => operation.report(step)).then(finish, (thrown: unknown) => {
    // The result never rejects, so a defect in `run` ends the operation as
    // a request nobody answered, and is logged where it can be found.
    console.error(`The operation ${id} stopped on an error`, thrown);
    finish({
      ok: false,
      status: 0,
      body: new TextResponseBody(
        thrown instanceof Error ? thrown.message : String(thrown),
      ),
      answeredBy: "nobody",
    });
  });
  return operation;
}

/** `operation` with its result read another way: the same steps, for a page
 * that is answered a different end. */
export function mappedOperation<Step extends string, From, To>(
  operation: Operation<Step, From>,
  map: (result: ClientResult<From>) => ClientResult<To>,
): Operation<Step, To> {
  return {
    id: operation.id,
    subscribe: (listener) => operation.subscribe(listener),
    result: operation.result.then(map),
  };
}

/** An operation that was over by the time it was asked for: `step` is the
 * one it ended on. */
export function endedOperation<Step extends string, Result>(
  id: string,
  step: Step,
  result: ClientResult<Result>,
): Operation<Step, Result> {
  return runOperation(
    id,
    step,
    () => Promise.resolve(result),
    () => step,
  );
}
