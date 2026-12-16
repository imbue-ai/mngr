// The page's error reporting put together: what the window raises is read,
// bounded, asked about and sent
// (specs/web-desktop-consolidation/phase_5_web_error_reporting.md, section 8).

import { browserSchedule } from "../lifecycle/operation";
import type { Schedule } from "../lifecycle/operation";
import type { ErrorCapture } from "./capture";
import { createFrameResolver, createPageFrameWorker } from "./frameResolver";
import type { PlatformErrorReports } from "./platform";
import { createErrorReporter } from "./reporter";
import { createSender } from "./sender";
import type { SenderDeps } from "./sender";

/** The uncaught error a page load raises when its address asks for one, to
 * show that its tier delivers a report. Its text is the connector's own
 * probe's, so one search finds both. */
export class ReportingProbeError extends Error {
  constructor(marker: string) {
    super(`reporting probe error (marker=${marker})`);
    this.name = "ReportingProbeError";
  }
}

export interface StartDeps {
  /** The page's own origin. */
  readonly origin: string;
  readonly userAgent: string;
  readonly fetch?: SenderDeps["fetch"];
  readonly now?: () => number;
  readonly schedule?: Schedule;
  /** Resolves a report's frames: with the page's source maps, in a worker,
   * when left out. */
  readonly resolveFrames?: SenderDeps["resolveFrames"];
  /** Runs `raise` with nothing around it to catch what it throws: in a task
   * of its own when left out. */
  readonly raiseUncaught?: (raise: () => void) => void;
}

/** Start reporting what `capture` catches, as `reports` allows. */
export function startErrorReports(
  reports: PlatformErrorReports,
  capture: ErrorCapture,
  deps: StartDeps,
): void {
  const schedule = deps.schedule ?? browserSchedule;
  const sender = createSender({
    origin: deps.origin,
    userAgent: deps.userAgent,
    fetch: deps.fetch,
    resolveFrames:
      deps.resolveFrames ??
      createFrameResolver({
        origin: deps.origin,
        createWorker: createPageFrameWorker,
        schedule,
      }),
  });
  const reporter = createErrorReporter({
    platform: reports,
    send: sender.send,
    wouldReport: sender.wouldReport,
    now: deps.now,
    schedule,
  });
  capture.deliverTo((failure) => reporter.report(failure));

  const marker = reports.probeMarker();
  if (marker === null) return;
  const raiseUncaught =
    deps.raiseUncaught ?? ((raise: () => void) => schedule(raise, 0));
  raiseUncaught(() => {
    throw new ReportingProbeError(marker);
  });
}
