// The shares the account holds, on the desktop: the shared methods over the
// account's pass-through, with what the local backend alone knows and does.
// It says which of the account's workspaces this computer runs, and it stops
// sharing one of those itself, since that writes into the workspace over SSH.

import { createShares } from "../../connector/shares";
import type { ConnectorShares } from "../../connector/shares";
import type { RequestResult } from "../../result";
import { segment } from "../paths";
import { connectorFetcher } from "../transport";
import type { DesktopTransport } from "../transport";

/** The backend's handlers for the shares of one account. */
export interface DesktopSharesBackend {
  /** The account's email, and the workspaces this computer runs for it. */
  hosted(): Promise<RequestResult>;
  /** Stop sharing the workspace this computer runs on `hostId`. */
  stopSharing(hostId: string): Promise<RequestResult>;
}

export function createDesktopSharesBackend(
  transport: DesktopTransport,
  accountId: string,
): DesktopSharesBackend {
  const sharesPath = `/api/v1/account-shares/${segment(accountId)}`;
  return {
    hosted: () => transport.json(`${sharesPath}/hosted`),
    stopSharing: (hostId) =>
      transport.json(`${sharesPath}/${segment(hostId)}`, { method: "DELETE" }),
  };
}

interface HostedAnswer {
  email: string;
  workspace_ids: string[];
}

function isHostedAnswer(body: unknown): body is HostedAnswer {
  if (typeof body !== "object" || body === null) return false;
  const answer = body as Record<string, unknown>;
  return (
    typeof answer.email === "string" &&
    Array.isArray(answer.workspace_ids) &&
    answer.workspace_ids.every((id) => typeof id === "string")
  );
}

export function createDesktopShares(
  transport: DesktopTransport,
  accountId: string,
): ConnectorShares {
  const backend = createDesktopSharesBackend(transport, accountId);
  const shares = createShares(connectorFetcher(transport.raw, accountId), {
    stopSharing: backend.stopSharing,
  });
  return {
    list: async () => {
      const hosted = await backend.hosted();
      if (!hosted.ok) return hosted;
      // Without what this computer runs, a share it has to stop itself
      // would read as one to remove at the connector alone.
      if (!isHostedAnswer(hosted.body))
        return {
          ok: false,
          status: hosted.status,
          body: {
            error:
              "The app did not say which of this account's workspaces this computer runs.",
          },
        };
      return shares.list(
        { userId: accountId, email: hosted.body.email },
        new Set(hosted.body.workspace_ids),
      );
    },
    remove: shares.remove,
  };
}
