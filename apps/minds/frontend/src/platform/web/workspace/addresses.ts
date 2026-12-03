// A workspace's addresses on the web, where it is reached at its share
// address: each of its services answers under a label of the workspace's own
// domain (`https://<label>.<domain>`), and the shell's label is the one a
// visitor enters through.
//
// An address is answered from what is known of a workspace's share address
// (reach.ts), which the page learns by asking the connector. A workspace
// whose address is not known yet has no page to load.
//
// A tab of its own opens the workspace as this tab does: at the app's own
// page for it, which frames the workspace under the app's bar. A browser that
// keeps no session for a workspace in a frame (reach.ts) is given the
// workspace's own address instead: a visit there is not framed, and is the
// one way such a browser shows the workspace.
//
// Every address the page loads names the page's account (expectedUser.ts).

import type { WorkspaceAddresses } from "../../workspace/addresses";
import { withExpectedUserId } from "./expectedUser";
import type { BrowserCheck, WorkspaceAddressBook } from "./reach";

/** What a frame loads for a workspace with no address known. */
const NO_ADDRESS = "about:blank";

const ENTRY_PATH = /^\/goto\/([^/]+)(?:\/|$)/;

/** The address that enters a workspace: a path of the app's own, which the
 * app reads back with `workspaceIdOf` and never loads. */
export function webEntryUrl(workspaceId: string): string {
  return `/goto/${encodeURIComponent(workspaceId)}/`;
}

function hostnameOf(address: string): string | null {
  try {
    const parsed = new URL(address);
    return parsed.protocol === "https:" ? parsed.hostname.toLowerCase() : null;
  } catch {
    return null;
  }
}

/** `routePrefix` is the path the app's own pages are served under, and
 * `accountId` answers the page's account ("" when none is signed in). */
export function createWebAddresses(
  known: WorkspaceAddressBook,
  routePrefix: string,
  browser: Pick<BrowserCheck, "isUnsupported">,
  accountId: () => string,
): WorkspaceAddresses {
  /** The workspace whose domain `hostname` is under a label of. */
  function workspaceAtHost(hostname: string): string | null {
    for (const [workspaceId, address] of known.all())
      if (hostname.endsWith(`.${address.domain.toLowerCase()}`))
        return workspaceId;
    return null;
  }

  function shellUrl(workspaceId: string, query: string): string {
    const address = known.get(workspaceId);
    return address === null
      ? NO_ADDRESS
      : withExpectedUserId(
          `https://${address.entryLabel}.${address.domain}/${query}`,
          accountId(),
        );
  }

  return {
    entryUrl: webEntryUrl,
    tabUrl: (workspaceId) =>
      browser.isUnsupported() && known.get(workspaceId) !== null
        ? shellUrl(workspaceId, "")
        : `${routePrefix}/workspace/${encodeURIComponent(workspaceId)}`,
    // A popout asks the workspace's shell for one window through that
    // shell's own `?solo=`; `reopened=1` beside it tells the shell to trust
    // its stored layout at once.
    frameUrl: (workspaceId, soloWindowId, isSoloReopened) =>
      shellUrl(
        workspaceId,
        soloWindowId === null
          ? ""
          : `?solo=${encodeURIComponent(soloWindowId)}${isSoloReopened ? "&reopened=1" : ""}`,
      ),
    sharedFrameUrl: (link) => withExpectedUserId(link, accountId()),
    appUrl: (workspaceId, label) => {
      const address = known.get(workspaceId);
      return label === "" || address === null
        ? null
        : `https://${label}.${address.domain}/`;
    },
    isFrameOrigin: (origin) => {
      const hostname = hostnameOf(origin);
      return hostname !== null && workspaceAtHost(hostname) !== null;
    },
    workspaceIdOf: (address) => {
      if (!address) return null;
      const hostname = hostnameOf(address);
      if (hostname !== null) {
        const workspaceId = workspaceAtHost(hostname);
        if (workspaceId !== null) return workspaceId;
      }
      try {
        const base =
          typeof window !== "undefined"
            ? window.location.origin
            : "http://localhost";
        const entry = new URL(address, base).pathname.match(ENTRY_PATH);
        return entry === null ? null : decodeURIComponent(entry[1]);
      } catch {
        return null;
      }
    },
  };
}
