// What others have shared with the account, on the desktop: the shared
// methods over the account's pass-through, with what the local
// backend does for them.
//
// - The window's frame has no session with the connector, so an open asks
//   the backend for the address that signs the frame in on its way.
// - A share's gateway admits a page's request only from the connector's own
//   pages, so the backend asks a pasted link's address in the window's place.
// - The backend keeps its own copy of the listing and of the account's
//   entries, which the workspaces frame and the gate over this computer's
//   owner routes read, so it is told to read both again after each change.

import { createSharedWithMe } from "../../connector/sharedWithMe";
import type { ConnectorSharedWithMe } from "../../connector/sharedWithMe";
import type { RequestResult } from "../../result";
import { JSON_HEADERS } from "../paths";
import { connectorFetcher } from "../transport";
import type { DesktopTransport } from "../transport";

const SHARED_WITH_ME_PATH = "/ui/api/shared-with-me";

/** The backend's handlers for what is shared with the account. */
export interface DesktopSharedWithMeBackend {
  /** Read the account's listing and entries again from the connector. */
  refresh(): Promise<RequestResult>;
  /** The address that signs the window's frame in on its way to `link`. */
  handoff(link: string): Promise<RequestResult>;
  /** Whether `link` is the address of a shared workspace that answers now. */
  checkLink(link: string): Promise<RequestResult>;
}

export function createDesktopSharedWithMeBackend(
  transport: DesktopTransport,
  accountId: string,
): DesktopSharedWithMeBackend {
  function post(path: string, body?: unknown): Promise<RequestResult> {
    return transport.request(
      `${SHARED_WITH_ME_PATH}${path}?account=${encodeURIComponent(accountId)}`,
      {
        method: "POST",
        credentials: "same-origin",
        headers: body === undefined ? undefined : JSON_HEADERS,
        body: body === undefined ? undefined : JSON.stringify(body),
      },
    );
  }
  return {
    refresh: () => post("/refresh"),
    handoff: (link) => post("/handoff", { link }),
    checkLink: (link) => post("/link-check", { link }),
  };
}

function fieldOf(result: RequestResult, name: string): unknown {
  const body = result.ok ? result.body : null;
  return typeof body === "object" && body !== null
    ? (body as Record<string, unknown>)[name]
    : undefined;
}

export function createDesktopSharedWithMe(
  transport: DesktopTransport,
  accountId: string,
): ConnectorSharedWithMe {
  const backend = createDesktopSharedWithMeBackend(transport, accountId);
  return createSharedWithMe(
    connectorFetcher(transport.raw, accountId),
    accountId,
    {
      // A backend that could not be told reads both again at its next sync.
      onChanged: async () => {
        await backend.refresh();
      },
      redeemUrlFor: async (link) => {
        const redeemUrl = fieldOf(await backend.handoff(link), "redeem_url");
        return typeof redeemUrl === "string" ? redeemUrl : null;
      },
      isShareOrigin: async (link) =>
        fieldOf(await backend.checkLink(link), "is_share") === true,
    },
  );
}
