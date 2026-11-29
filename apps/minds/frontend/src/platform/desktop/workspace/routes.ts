// A workspace's routes on the desktop: each request travels under the
// workspace pass-through, over the local forward.

import { answeredByOf } from "../../result";
import {
  LOGIN_LAPSED_STATUS,
  NEWER_WORKSPACE_CODE,
} from "../../workspace/refusals";
import {
  CARRIER_REFUSED_LOGIN,
  CARRIER_REFUSED_NEWER_WORKSPACE,
  createWorkspaceRoutes,
  WORKSPACE_SHELL_SERVICE_NAME,
} from "../../workspace/routes";
import type {
  CarriersOwnAnswer,
  WorkspaceRoutes,
} from "../../workspace/routes";
import { workspaceServiceFetcher } from "../transport";
import type { DesktopTransport } from "../transport";

const NEWER_WORKSPACE_REFUSAL_STATUS = 409;

/** How the local forward says it answered a request itself. */
const FORWARD_REASON_HEADER = "X-Mngr-Forward-Reason";

/** The code of a refusal the backend answered itself; "" when its body names none. */
async function ownRefusalCodeOf(response: Response): Promise<string> {
  try {
    const body: unknown = await response.clone().json();
    const code = (body as { code?: unknown } | null)?.code;
    return typeof code === "string" ? code : "";
  } catch {
    return "";
  }
}

/** Why a response is not the workspace's: the backend answered without
 * passing the request on, or the forward answered for itself. The backend
 * passes nothing but the status read on to a workspace that is too new for
 * it, and that refusal of its own is read as what it says, as is its
 * refusal of a window whose login with it has lapsed. */
export async function desktopCarriersOwnAnswer(
  response: Response,
): Promise<CarriersOwnAnswer> {
  if (answeredByOf(response) !== "upstream") {
    if (response.status === LOGIN_LAPSED_STATUS) return CARRIER_REFUSED_LOGIN;
    return response.status === NEWER_WORKSPACE_REFUSAL_STATUS &&
      (await ownRefusalCodeOf(response)) === NEWER_WORKSPACE_CODE
      ? CARRIER_REFUSED_NEWER_WORKSPACE
      : `the app did not pass the request on (HTTP ${response.status})`;
  }
  // A fake response in a test may carry no headers at all.
  const reason = response.headers?.get(FORWARD_REASON_HEADER) ?? null;
  return reason === null ? null : `the forward answered ${reason}`;
}

export function createDesktopWorkspaceRoutes(
  transport: DesktopTransport,
  now: () => number = Date.now,
): WorkspaceRoutes {
  return createWorkspaceRoutes(
    (workspaceId) =>
      workspaceServiceFetcher(
        transport.raw,
        workspaceId,
        WORKSPACE_SHELL_SERVICE_NAME,
      ),
    desktopCarriersOwnAnswer,
    // The desktop is an installed app, which is updated.
    "UPDATE_APP",
    now,
  );
}
