// First-run onboarding transitions and the install's onboarding progress:
// answer the error-reporting consent question, mark onboarding complete, and the
// in-memory copy of "is this install past the start flow?" the home page's
// redirect reads. Thin wrappers over the computer client's onboarding
// methods so the pages stay declarative and the transitions are unit-testable.

import { askComputer } from "../platform/adapter";
import type { PlatformAdapter } from "../platform/adapter";
import { jsonOf } from "../platform/answers";
import { getPlatform } from "../platform/current";

/**
 * Whether this install is past the first-run start flow, as this window knows
 * it. Seeded from the bootstrap document and flipped locally the moment the
 * SPA completes onboarding itself (a start-flow sign-in landing on an account
 * that has workspaces, or a create submission), so the home page's redirect
 * never fires against a seed that the server has since moved past.
 */
export class OnboardingProgress {
  isComplete = true;

  seed(isComplete: boolean): void {
    this.isComplete = isComplete;
  }

  markComplete(): void {
    this.isComplete = true;
  }
}

/** One copy for the window: every page reads and flips the same value. */
export const onboardingProgress = new OnboardingProgress();

export const REPORTING_CONSENT_QUESTION = "Is it ok if we report data to help improve Studio?";
/** What error reports hold and how long they are kept: the part every surface that explains reporting shares. */
export const REPORTING_DETAIL_BODY =
  "Error reports include details about what went wrong and how " +
  "your Studio is set up. We try to remove anything personal, but sometimes something identifying, like an email " +
  "address, gets through. Your privacy matters to us, so we do our best to delete error data within 30 days. If " +
  "you change your mind, you can turn error reporting on or off in Settings → Error reporting.";
export const REPORTING_MORE_DETAIL = `We want you to know what you're saying yes to. ${REPORTING_DETAIL_BODY}`;

/** POST the answer to the error-reporting question (whether error data may be reported); resolves true when
 *  it was recorded. */
export async function recordErrorReportingConsent(
  isReportingAllowed: boolean,
  platform: PlatformAdapter = getPlatform(),
): Promise<boolean> {
  const result = await askComputer(platform, "hasComputer", (computer) =>
    computer.onboarding.recordConsent(isReportingAllowed),
  );
  return result.ok;
}

/**
 * Where the start flow's existing-login sign-in should land, as the backend
 * knows it: "done" with the account's synced-workspace count once the first
 * record fetch has finished (or the records were already local), "pending"
 * while it is still in flight, "failed" when the last fetch could not reach
 * the sync service.
 */
export interface SigninLanding {
  state: "pending" | "done" | "failed";
  workspace_count: number;
}

/** GET the landing answer for the account the existing-login sign-in reported. */
export async function fetchSigninLanding(
  accountId: string,
  platform: PlatformAdapter = getPlatform(),
): Promise<SigninLanding> {
  const result = await askComputer(platform, "hasComputer", (computer) => computer.onboarding.signinLanding(accountId));
  if (!result.ok) throw new Error(`The signin-landing route answered ${result.status}`);
  const body = jsonOf(result.body) as Partial<SigninLanding>;
  const state = body.state === "pending" || body.state === "failed" ? body.state : "done";
  return {
    state,
    workspace_count: typeof body.workspace_count === "number" ? body.workspace_count : 0,
  };
}

/**
 * POST the onboarding-complete fact; resolves true when recorded. The local
 * copy flips regardless of the outcome: the user did complete the flow, and a
 * failed write only means the next launch may ask again.
 */
export async function markOnboardingComplete(
  platform: PlatformAdapter = getPlatform(),
  progress: OnboardingProgress = onboardingProgress,
): Promise<boolean> {
  progress.markComplete();
  const result = await askComputer(platform, "hasComputer", (computer) => computer.onboarding.complete());
  return result.ok;
}
