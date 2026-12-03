// A workspace's addresses on the desktop, where the local forward serves it:
// `/goto/<workspace id>/` enters it, and each of its apps answers under a
// label of the workspace's own origin (`<label>.<workspace id>.localhost`).

import type { WorkspaceAddresses } from "../../workspace/addresses";

// The canonical content origin is agent-keyed (the workspace id); host-keyed
// origins are the legacy shape a stale frame may still sit on before the
// plugin's redirect heals it, so both families are expected senders.
const WORKSPACE_ORIGIN_FAMILY =
  /^(?:[a-z0-9_-]+\.)*(?:host|agent)-[a-f0-9]+\.(?:localhost|127\.0\.0\.1)$/i;

/** The forward's origin as the page was served with it; "" when it was served with none. */
function servedForwardOrigin(): string {
  if (typeof window === "undefined") return "";
  return window.__MINDS_BOOTSTRAP__?.seed.mngr_forward_origin ?? "";
}

function entryUrl(workspaceId: string, origin = ""): string {
  return origin + "/goto/" + workspaceId + "/";
}

function isFrameOrigin(origin: string): boolean {
  try {
    return WORKSPACE_ORIGIN_FAMILY.test(new URL(origin).hostname);
  } catch {
    return false;
  }
}

function workspaceIdOf(address: string): string | null {
  if (!address) return null;
  try {
    const base =
      typeof window !== "undefined"
        ? window.location.origin
        : "http://localhost";
    const parsed = new URL(address, base);
    const hostMatch = parsed.hostname.match(
      /^(?:[a-z0-9_-]+\.)*((?:agent|host)-[a-f0-9]+)\.localhost$/i,
    );
    if (hostMatch) return hostMatch[1];
    const pathMatch = (parsed.pathname + parsed.search).match(
      /^\/(?:goto|forward-bridge)(?:[/?]\S*?)?\/?((?:agent|host)-[a-f0-9]+)(?:\/|$|%2F)/i,
    );
    if (pathMatch) return pathMatch[1];
    const plainGoto = parsed.pathname.match(
      /^\/goto\/((?:agent|host)-[a-f0-9]+)(?:\/|$)/i,
    );
    if (plainGoto) return plainGoto[1];
    // Stale persisted URLs from pre-SPA sessions still carry the old wrapper
    // shape; accept them so restore never drops a window on upgrade.
    return parsed.pathname === "/_chrome"
      ? parsed.searchParams.get("agent")
      : null;
  } catch {
    return null;
  }
}

/** `forwardOrigin` answers the local forward's origin, "" while it is not known. */
export function createDesktopAddresses(
  forwardOrigin: () => string = servedForwardOrigin,
): WorkspaceAddresses {
  return {
    entryUrl: (workspaceId) => entryUrl(workspaceId),
    tabUrl: (workspaceId) => entryUrl(workspaceId, forwardOrigin()),
    // The frame goes through the bridge, which forwards to `next`. A popout
    // asks the workspace's shell for one window through that shell's own
    // `?solo=`, which rides inside the entry address's `next`; `reopened=1`
    // beside it tells that shell to trust its stored layout at once.
    frameUrl: (workspaceId, soloWindowId, isSoloReopened) => {
      const entry = entryUrl(workspaceId);
      if (soloWindowId === null)
        return "/forward-bridge?next=" + encodeURIComponent(entry);
      const soloPath =
        "/?solo=" +
        encodeURIComponent(soloWindowId) +
        (isSoloReopened ? "&reopened=1" : "");
      const bridgeNext = entry + "?next=" + encodeURIComponent(soloPath);
      return "/forward-bridge?next=" + encodeURIComponent(bridgeNext);
    },
    // Each window's partition is its account's alone, so the share's own
    // sign-in already signs the frame in as the window's account.
    sharedFrameUrl: (link) => link,
    appUrl: (workspaceId, label) => {
      const origin = forwardOrigin();
      if (label === "" || origin === "") return null;
      try {
        const forward = new URL(origin);
        const port = forward.port === "" ? "" : `:${forward.port}`;
        return `${forward.protocol}//${label}.${workspaceId}.localhost${port}/`;
      } catch {
        return null;
      }
    },
    isFrameOrigin,
    workspaceIdOf,
  };
}
