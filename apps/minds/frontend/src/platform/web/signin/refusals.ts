// What the web's browser sign-in refuses with. A failure of the sandbox a
// sign-in runs in is a refusal with a code of the web's own, so that every
// sentence a page shows for one is worded from a code
// (`src/machine/wording.ts`). A sign-in that failed or was ended is refused
// with the code the desktop's sign-in answers.

import type { RequestResult } from "../../result";

/** A request that was refused or went unanswered. */
export type Refusal = Extract<RequestResult, { ok: false }>;

export const WEB_SIGN_IN_CODES = [
  "SANDBOX_UNAVAILABLE",
  "SANDBOX_LIMIT",
  "SANDBOX_NOT_REACHED",
  "SANDBOX_EXPIRED",
] as const;

export type WebSignInCode = (typeof WEB_SIGN_IN_CODES)[number];

// A plain sentence for a log and for "See details", as an operation's own
// refusal carries one. No page shows it as its message.
const ERROR_BY_CODE: Readonly<Record<WebSignInCode, string>> = {
  SANDBOX_UNAVAILABLE: "No sign-in browser could be started.",
  SANDBOX_LIMIT:
    "The account has started as many sign-in browsers as it may for now.",
  SANDBOX_NOT_REACHED: "The sign-in browser gave no answer.",
  SANDBOX_EXPIRED: "The sign-in browser's time ran out.",
};

const STATUS_BY_CODE: Readonly<Record<WebSignInCode, number>> = {
  SANDBOX_UNAVAILABLE: 503,
  SANDBOX_LIMIT: 429,
  SANDBOX_NOT_REACHED: 502,
  SANDBOX_EXPIRED: 410,
};

function refusal(
  status: number,
  code: string,
  error: string,
  detail: string | null,
): Refusal {
  return {
    ok: false,
    status,
    body: { code, error, detail },
    answeredBy: "upstream",
  };
}

export function webSignInRefusal(
  code: WebSignInCode,
  detail: string | null = null,
): Refusal {
  return refusal(STATUS_BY_CODE[code], code, ERROR_BY_CODE[code], detail);
}

/** A login that ended without storing an account, with latchkey's reason. */
export function signInFailed(detail: string | null): Refusal {
  return refusal(
    422,
    "SIGN_IN_FAILED",
    "The sign-in ended without storing an account.",
    detail,
  );
}

export function signInCancelled(): Refusal {
  return refusal(409, "SIGN_IN_CANCELLED", "The sign-in was ended.", null);
}

/** A service the machine's catalog does not list, as a doorway refuses one. */
export function unknownService(service: string): Refusal {
  return refusal(
    404,
    "UNKNOWN_SERVICE",
    "The machine's catalog lists no such service.",
    service,
  );
}
