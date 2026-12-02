// A 401 from Imbue Studio on this computer: this window's own login with the
// app has lapsed. Trying again cannot help; restarting the app reconnects it
// (offer `restartAppActions` beside the error).

import { WINDOW_LOGIN_LAPSED_SENTENCE, responseDetails } from "./errors";
import type { RequestOutcome, UserFacingError } from "./errors";

/** A 401 a pass-through forwarded is the upstream refusing the account's
 * session, which a restart does nothing for. */
export function isReconnectNeeded(outcome: RequestOutcome): boolean {
  return outcome.status === 401 && outcome.answeredBy !== "upstream";
}

export function reconnectError(outcome: RequestOutcome): UserFacingError {
  return {
    message: WINDOW_LOGIN_LAPSED_SENTENCE,
    details: responseDetails(outcome),
  };
}
