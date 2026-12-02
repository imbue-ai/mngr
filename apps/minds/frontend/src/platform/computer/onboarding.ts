import type { RequestResult } from "../result";

/** This installation's first run. */
export interface ComputerOnboarding {
  /** Record the answer to whether error data may be reported. */
  recordConsent(isReportingAllowed: boolean): Promise<RequestResult>;
  /** Record that the first run is over. */
  complete(): Promise<RequestResult>;
  /** Where a sign-in during the first run should land: whether the
   * account's workspace records have arrived, and how many there are. */
  signinLanding(accountId: string): Promise<RequestResult>;
}
