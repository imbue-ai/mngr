// The answers a shared workspace method gives when it sent nothing, in the
// shape every page already reads a refusal in: a sentence under `error`, the
// workspace's own words under `detail`, and a `code` that names the case.
// The one exception is a client whose login with what carries its requests
// has lapsed: that is answered as the carrier's own refusal, which every page
// already reads too.

import type { ClientResult, RequestOutcome } from "../result";
import { newerWorkspaceSentence } from "./routes";
import type { GettingCurrent } from "./routes";

export const NEWER_WORKSPACE_CODE = "NEWER_WORKSPACE";
/** The code of the refusal a platform with no older path gives for an
 * operation a workspace's template is too old to serve. */
export const NEEDS_DESKTOP_UPDATE_CODE = "NEEDS_DESKTOP_UPDATE";
/** The code of the refusal a platform gives for something only the desktop
 * app does, whose sentence says so. */
export const MANAGED_FROM_DESKTOP_CODE = "MANAGED_FROM_DESKTOP";

const REFUSAL_STATUS = 409;
const UNREACHED_STATUS = 502;
/** What a platform's own carrier answers a client whose login with it has
 * lapsed. */
export const LOGIN_LAPSED_STATUS = 401;

/** Whether a failure is the refusal of this client's own login by what
 * carries its requests, and not a refusal a server behind that made. */
export function isLoginLapsed(outcome: RequestOutcome): boolean {
  return (
    outcome.status === LOGIN_LAPSED_STATUS && outcome.answeredBy !== "upstream"
  );
}

/** The answer to anything this client's lapsed login with what carries its
 * requests kept from a workspace: that refusal as the carrier makes it, with
 * no code, so that a page words it as any such refusal and offers what
 * reconnects the client. Nothing is known to be wrong with the workspace. */
export function loginLapsedFailure<T>(): ClientResult<T> {
  return {
    ok: false,
    status: LOGIN_LAPSED_STATUS,
    body: { error: "Not authenticated" },
    answeredBy: "backend",
  };
}

/** The refusal of anything this build would do inside a workspace whose
 * compatibility number it does not know. Its sentence ends on how the
 * platform's client gets current (`routes.gettingCurrent`). For an installed
 * app the remedy names the app's own update, which a page offers where the
 * app updates itself. `reason`, when given, rides along under `reason`, for
 * a method whose refusals name one. */
export function newerWorkspaceFailure<T>(
  gettingCurrent: GettingCurrent,
  reason?: string,
): ClientResult<T> {
  return {
    ok: false,
    status: REFUSAL_STATUS,
    body: {
      error: newerWorkspaceSentence(gettingCurrent),
      code: NEWER_WORKSPACE_CODE,
      ...(gettingCurrent === "UPDATE_APP" ? { remedy: "UPDATE_APP" } : {}),
      ...(reason === undefined ? {} : { reason }),
    },
    answeredBy: "upstream",
  };
}

/** A workspace's refusal of what it was asked, or this client's on its
 * behalf. */
export function refusalFailure<T>(
  sentence: string,
  code: string,
  detail = "",
): ClientResult<T> {
  return {
    ok: false,
    status: REFUSAL_STATUS,
    body: { error: sentence, detail, code },
    answeredBy: "upstream",
  };
}

/** A workspace that could not be asked, or that failed what it was asked. */
export function unreachedFailure<T>(
  sentence: string,
  code: string,
  detail = "",
): ClientResult<T> {
  return {
    ok: false,
    status: UNREACHED_STATUS,
    body: { error: sentence, detail, code },
    answeredBy: "upstream",
  };
}
