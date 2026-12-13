// How far along an operation the tab runs reads, where nothing measures it:
// an estimate from how long each of its steps usually takes.
//
// The desktop's backend measures a create and answers a percent, a rate and a
// cap, which the creating page draws its bar from and moves along between
// readings (models/progress.ts). The web has no such measure: its create is
// one long request to the connector and a wait for the workspace. So each
// step is given the time it is expected to take, and a reading is made as the
// step begins: the bar stands at the share of the steps before it, and moves
// at the step's own pace to most of the step's share by the time the step was
// expected to end. A step that runs longer keeps moving, by half of what is
// left of its share for every further expected time, so it never stops and
// never reads as done.

import type { WeightedReading } from "../../lifecycle/operation";

/** The seconds each step of an operation is expected to take, in the order
 * the operation takes them. A step that is not listed ends the operation. */
export type StepPlan<Step extends string> = readonly (readonly [
  Step,
  number,
])[];

/** What an operation needs to estimate its own progress. */
export interface StepEstimate<Step extends string> {
  readonly plan: StepPlan<Step>;
  /** The time, in milliseconds since the epoch. */
  readonly now: () => number;
}

/** How much of a step's share the bar covers by the time the step was
 * expected to end, as the desktop's measure has it
 * (`_FRACTION_AT_EXPECTED_TIME` in create_progress.py). */
const FRACTION_AT_EXPECTED_TIME = 0.8;

/** The most of a step's share the bar covers while the step runs, however
 * long it runs (`_MAX_RUNNING_FRACTION` in create_progress.py). */
const MAX_RUNNING_FRACTION = 0.99;

/** The reading of an operation that has just begun `step`; null for a step
 * the plan does not list, and for a plan that takes no time at all, which
 * has no shares to read. */
export function readingAtStepStart<Step extends string>(
  estimate: StepEstimate<Step>,
  step: Step,
): WeightedReading | null {
  const index = estimate.plan.findIndex(([planned]) => planned === step);
  if (index === -1) return null;
  const secondsOf = (steps: StepPlan<Step>): number =>
    steps.reduce((sum, [, seconds]) => sum + seconds, 0);
  const totalSeconds = secondsOf(estimate.plan);
  if (totalSeconds <= 0) return null;
  const stepSeconds = estimate.plan[index][1];
  const percent =
    (100 * secondsOf(estimate.plan.slice(0, index))) / totalSeconds;
  const percentCap =
    percent + (100 * FRACTION_AT_EXPECTED_TIME * stepSeconds) / totalSeconds;
  return {
    progress: {
      percent,
      percent_cap: percentCap,
      // A step's share over its time, which is the same for every step, so a
      // step planned at no time divides nothing: its bar holds where it begins.
      percent_per_second: (100 * FRACTION_AT_EXPECTED_TIME) / totalSeconds,
      // An estimate from fixed durations has no remaining time worth saying.
      remaining_text: "",
      is_over_a_minute_left: false,
      current_label: "",
      steps: [],
      ...(stepSeconds > 0
        ? {
            overrun: {
              expected_seconds: stepSeconds,
              percent_limit:
                percent +
                (100 * MAX_RUNNING_FRACTION * stepSeconds) / totalSeconds,
            },
          }
        : {}),
    },
    readAtMs: estimate.now(),
  };
}
