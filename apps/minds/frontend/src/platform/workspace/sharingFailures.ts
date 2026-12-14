// How a sharing operation that did not succeed answers, whichever platform
// carried it out: a sentence under `error`, the full account behind the
// share panel's "See details", and the `reason` the panel words its own
// sentence from. The desktop's backend answers the same body for a workspace
// on a template from before the routes (sharing_handler.py's
// SharingFailureReason).

import {
  connectorFailureOf,
  connectorReadFailureKindOf,
} from "../connector/failure";
import type { ConnectorReadFailureKind } from "../connector/failure";
import type { SharingGrantsDocument } from "../../models/workspaceOptions";
import type { ClientResult, RequestOutcome, RequestResult } from "../result";
import { newerWorkspaceFailure } from "./refusals";
import type { GettingCurrent, WorkspaceRoutes } from "./routes";
import type { GrantRefusal } from "./shareGrantRules";

export type SharingFailureReason =
  // The app cannot ask Imbue Cloud anything.
  | "UNAVAILABLE"
  // Nobody is signed in here.
  | "NOT_SIGNED_IN"
  // The account that shares the workspace is not signed in here.
  | "OWNER_SIGNED_OUT"
  // The workspace is shared from no account.
  | "NOT_LINKED"
  // Which accounts are signed in here could not be read, so nothing says
  // whether one of them shares the workspace.
  | "ACCOUNTS_UNREADABLE"
  // The workspace's machine is not known, so nothing says which share is its.
  | "WORKSPACE_UNKNOWN"
  | "SIGN_IN_EXPIRED"
  | "EMAIL_NOT_VERIFIED"
  // Imbue Cloud failed or refused in a way no other reason names.
  | "CONNECTOR_FAILED"
  // The workspace could not be asked (stopped, or not answering).
  | "WORKSPACE_UNREACHABLE"
  // The workspace's template has no way to do what was asked.
  | "WORKSPACE_TOO_OLD"
  // The workspace's template is newer than this build can work with.
  | "NEWER_WORKSPACE"
  // The workspace's list of who it is shared with cannot be read back.
  | "GRANTS_UNREADABLE"
  // The workspace did not take the write.
  | "WRITE_FAILED"
  // The grants name entries that must not be granted.
  | "GRANTS_REFUSED"
  // The grants changed after the ones a save was built on were read, so the
  // save was not written over them.
  | "GRANTS_MOVED"
  // The workspace has no address on the web.
  | "NOT_PUBLISHED"
  // The workspace's template predates visiting agents.
  | "AGENTS_UNSUPPORTED"
  // The workspace refused to invite an agent to what was asked.
  | "AGENT_INVITE_REFUSED"
  // The visiting agent to revoke is not known to the workspace any more.
  | "AGENT_GONE"
  // The workspace refused to change a visiting agent's apps as asked.
  | "AGENT_EDIT_REFUSED"
  // The invite to cancel is not waiting any more: it was used, cancelled, or
  // has expired.
  | "AGENT_INVITE_GONE";

/** The status of a sharing failure whose cause is a server behind the one
 * that was asked. */
const SHARING_FAILURE_STATUS = 502;
const GRANTS_REFUSED_STATUS = 400;

export type SharingFailure = { ok: false } & RequestOutcome;

export function sharingFailure(
  reason: SharingFailureReason,
  message: string,
  status: number = SHARING_FAILURE_STATUS,
): SharingFailure {
  return { ok: false, status, body: { error: message, reason } };
}

/** The refusal of a sharing operation inside a workspace on a template this
 * build is too old for: the one every workspace method gives, under the
 * reason the share panel words. */
export function newerWorkspaceSharingFailure<T>(
  gettingCurrent: GettingCurrent,
): ClientResult<T> {
  const reason: SharingFailureReason = "NEWER_WORKSPACE";
  return newerWorkspaceFailure(gettingCurrent, reason);
}

/** Run `act` unless the workspace is on a template this build is too old
 * for. What `act` does is the same on every older template, so nothing else
 * about the workspace's status is read. */
export async function unlessNewerWorkspace(
  routes: WorkspaceRoutes,
  workspaceId: string,
  act: () => Promise<RequestResult>,
): Promise<RequestResult> {
  const way = await routes.pathFor(workspaceId, "sharing.read");
  return way.path === "NEWER_WORKSPACE"
    ? newerWorkspaceSharingFailure(routes.gettingCurrent)
    : act();
}

/** A save refused for the entries it carries, each named so the panel can
 * mark its row. `written` is the grants the workspace stored before the
 * refusal came, which the caller's next save is built on; null for a refusal
 * that wrote nothing. */
export function grantsRefusedFailure(
  refusals: readonly GrantRefusal[],
  written: SharingGrantsDocument | null,
): SharingFailure {
  return {
    ok: false,
    status: GRANTS_REFUSED_STATUS,
    body: {
      error: "grant_refused",
      refusals,
      ...(written === null ? {} : { grants: written }),
    },
  };
}

const REASON_BY_READ_FAILURE: Record<
  ConnectorReadFailureKind,
  SharingFailureReason
> = {
  NOT_SIGNED_IN: "OWNER_SIGNED_OUT",
  NOT_CONFIGURED: "UNAVAILABLE",
  SESSION_REJECTED: "SIGN_IN_EXPIRED",
  EMAIL_NOT_VERIFIED: "EMAIL_NOT_VERIFIED",
  CLIENT_TOO_OLD: "CONNECTOR_FAILED",
  FAILED: "CONNECTOR_FAILED",
};

const SIGN_IN_REASONS: ReadonlySet<SharingFailureReason> = new Set([
  "OWNER_SIGNED_OUT",
  "UNAVAILABLE",
  "SIGN_IN_EXPIRED",
]);

/** The reason a failed connector call gives a sharing operation. */
export function sharingReasonOfConnectorFailure(
  outcome: RequestOutcome,
): SharingFailureReason {
  return REASON_BY_READ_FAILURE[connectorReadFailureKindOf(outcome)];
}

/** A failed connector call as a sharing failure. `context` says which call
 * failed, and the connector's own words follow it. A request nothing
 * answered, and a refusal of the window's own login, stay as they are: the
 * panel already words both. */
export function sharingFailureOfConnector(
  context: string,
  outcome: RequestOutcome,
): SharingFailure {
  const isWindowLoginRefused =
    outcome.answeredBy !== "upstream" && outcome.status === 401;
  if (outcome.status === 0 || isWindowLoginRefused)
    return { ok: false, ...outcome };
  const said = connectorFailureOf(outcome).message || `HTTP ${outcome.status}`;
  return sharingFailure(
    sharingReasonOfConnectorFailure(outcome),
    `${context}: ${said}`,
  );
}

/** A failed connector call as the outcome the share panel words. A failure
 * of the account's sign-in, which the user can mend, gets its sharing reason;
 * any other stays the connector's own answer, which the panel shows behind
 * "See details". */
export function sharingOutcomeOfConnector(
  context: string,
  outcome: RequestOutcome,
): RequestOutcome {
  const reason = sharingReasonOfConnectorFailure(outcome);
  return SIGN_IN_REASONS.has(reason)
    ? sharingFailureOfConnector(context, outcome)
    : outcome;
}
