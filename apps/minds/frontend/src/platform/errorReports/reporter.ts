// What becomes of a failure the page caught: whether it is considered at
// all, what the platform says of it, and what is held while the platform
// cannot say or nobody has answered
// (specs/web-desktop-consolidation/phase_5_web_error_reporting.md, sections
// 7.4 and 7.7).

import { browserSchedule } from "../lifecycle/operation";
import type { Schedule } from "../lifecycle/operation";
import type {
  PlatformErrorReports,
  ReportDestination,
  ReportProject,
  ReportingAnswer,
} from "./platform";
import { fingerprintOf } from "./thrown";
import type { ReportedFailure } from "./thrown";

/** How many failures a page considers in any one hour. A failure over the
 * limit is dropped before anything is asked or sent, so a loop costs the
 * page and Sentry a bounded amount. */
export const FAILURES_PER_HOUR = 10;
/** How long a failure waits before the platform is asked about it again. */
export const ASK_AGAIN_AFTER_MS = 30_000;
/** How many times the platform is asked again about one failure. */
export const ASK_AGAIN_LIMIT = 10;
/** How many failures are held for the answer of whoever makes the choice.
 * One raised while that many are held is dropped, so the ones held are the
 * earliest, the one that had the question asked among them. */
export const HELD_FOR_ANSWER_LIMIT = 10;

const HOUR_MS = 60 * 60 * 1000;

/** Sends one failure to where the platform said it goes. Making a report
 * ready takes time, so whatever sends one calls `isStillAllowed` as the last
 * thing it does before the report leaves, and lets it leave only on a yes. */
export type SendFailure = (
  failure: ReportedFailure,
  destination: ReportDestination,
  isStillAllowed: () => Promise<boolean>,
) => void | Promise<void>;

/** Whether a report would be made of a failure at all, were one for
 * `project` allowed: not of one that is no fault of the page's own code.
 * Nothing is sent to find out. */
export type WouldReport = (
  failure: ReportedFailure,
  project: ReportProject,
) => Promise<boolean>;

export interface ErrorReporterDeps {
  readonly platform: Pick<PlatformErrorReports, "ask">;
  readonly send: SendFailure;
  readonly wouldReport: WouldReport;
  readonly now?: () => number;
  readonly schedule?: Schedule;
}

export interface ErrorReporter {
  /** Take one failure the page caught. It never throws and never waits. */
  report(failure: ReportedFailure): void;
}

export function createErrorReporter(deps: ErrorReporterDeps): ErrorReporter {
  const now = deps.now ?? Date.now;
  const schedule = deps.schedule ?? browserSchedule;
  // When each failure of the last hour was taken up.
  let consideredAt: number[] = [];
  const sentFingerprints = new Set<string>();
  // The failures the platform is being asked about, that are held, or whose
  // report is being made ready.
  const undecidedFingerprints = new Set<string>();
  let heldForAnswerCount = 0;

  async function ask(): Promise<ReportingAnswer> {
    try {
      return await deps.platform.ask();
    } catch {
      return { kind: "UNKNOWN" };
    }
  }

  /** Whether `failure` waited for an answer that was then given. Only a
   * failure a report would be made of has anybody asked, and waits. */
  async function wasAnswered(
    failure: ReportedFailure,
    unanswered: Extract<ReportingAnswer, { kind: "UNANSWERED" }>,
  ): Promise<boolean> {
    try {
      if (!(await deps.wouldReport(failure, unanswered.project))) return false;
      if (heldForAnswerCount >= HELD_FOR_ANSWER_LIMIT) return false;
    } catch {
      return false;
    }
    heldForAnswerCount += 1;
    try {
      return await unanswered.whenAnswered();
    } catch {
      return false;
    } finally {
      heldForAnswerCount -= 1;
    }
  }

  async function decide(
    failure: ReportedFailure,
    fingerprint: string,
    asksLeft: number,
    // A failure waits for one answer: one that waited and finds the choice
    // unmade again is dropped.
    hasWaitedForAnswer = false,
  ): Promise<void> {
    const answer = await ask();
    if (answer.kind === "UNKNOWN" && asksLeft > 0) {
      schedule(
        () =>
          void decide(failure, fingerprint, asksLeft - 1, hasWaitedForAnswer),
        ASK_AGAIN_AFTER_MS,
      );
      return;
    }
    if (answer.kind === "UNANSWERED" && !hasWaitedForAnswer) {
      if (await wasAnswered(failure, answer))
        await decide(failure, fingerprint, ASK_AGAIN_LIMIT, true);
      else undecidedFingerprints.delete(fingerprint);
      return;
    }
    if (answer.kind !== "SEND") {
      undecidedFingerprints.delete(fingerprint);
      return;
    }
    try {
      await deps.send(failure, answer.destination, async () => {
        if ((await ask()).kind !== "SEND") return false;
        sentFingerprints.add(fingerprint);
        return true;
      });
    } catch {
      // A report that could not be sent is lost, and nothing else changes.
    } finally {
      undecidedFingerprints.delete(fingerprint);
    }
  }

  return {
    report(failure) {
      try {
        const fingerprint = fingerprintOf(failure);
        if (
          sentFingerprints.has(fingerprint) ||
          undecidedFingerprints.has(fingerprint)
        )
          return;
        const at = now();
        consideredAt = consideredAt.filter((taken) => at - taken < HOUR_MS);
        if (consideredAt.length >= FAILURES_PER_HOUR) return;
        consideredAt.push(at);
        undecidedFingerprints.add(fingerprint);
        void decide(failure, fingerprint, ASK_AGAIN_LIMIT);
      } catch {
        // Reporting never changes what the page does.
      }
    },
  };
}
