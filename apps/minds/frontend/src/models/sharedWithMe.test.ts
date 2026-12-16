import { afterEach, describe, expect, it, vi } from "vitest";
import type { UiWorkspaceEntry } from "../platform/feed/messages";
import type { UiSharedWorkspace } from "../generated/ui";
import {
  responseTo,
  SharedWithMeServers,
} from "../platform/connector/sharedWithMe.testing";
import { clearPlatformForTests } from "../platform/current";
import {
  forwardedResponse,
  SHARED_WORKSPACE_DOMAIN,
  sharedWorkspace,
  sharedWorkspaceEntry,
  workspacesMessage,
} from "../testing";
import {
  SharedWithMeError,
  homeSharedRows,
  isDeclinedInvitation,
  isHostOfShare,
  isInvitation,
  isRetryOffered,
  isShellLabel,
  isWorkspaceShare,
  openTargetApp,
  pastedLinkAppName,
  pastedLinkLabel,
  primaryTarget,
  relativeTimeLabel,
  sharedAppsOf,
  sharedActionErrorMessage,
  isShareLive,
  isSharedEntry,
  askedWorkspaceOwnerNote,
  ownedWorkspaceEntries,
  ownerLabel,
  primaryLink,
  shareKeyOfRouteId,
  sharedEntryForHost,
  sharedRouteId,
  sharedWithMeApi,
  sharedWorkspaceOwnerNote,
  statusLabel,
  verdictLabel,
} from "./sharedWithMe";

const DOMAIN = SHARED_WORKSPACE_DOMAIN;

/** An entry of the account's own: the fields a row needs, keyed as given. */
function entry(overrides: Partial<UiWorkspaceEntry> = {}): UiWorkspaceEntry {
  return sharedWorkspaceEntry(
    {},
    { id: "agent-" + "1".repeat(32), name: "Alpha", is_owned: true, share: null, ...overrides },
  );
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  // The page's own platform holds what it read of an account for the next call.
  clearPlatformForTests();
});

describe("shared row helpers", () => {
  it("recognizes a shared row only when it is not owned and carries a share", () => {
    expect(isSharedEntry(sharedWorkspaceEntry())).toBe(true);
    expect(isSharedEntry(entry())).toBe(false);
    expect(isSharedEntry(entry({ is_owned: false }))).toBe(false);
  });

  it("keeps only the account's own rows for the pickers that act as an owner", () => {
    const owned = entry({ id: "agent-" + "2".repeat(32) });
    const shared = sharedWorkspaceEntry();
    expect(ownedWorkspaceEntries([shared, owned])).toEqual([owned]);
    expect(ownedWorkspaceEntries([])).toEqual([]);
  });

  it("routes a coordinate-shaped key as itself and a digest key through the shared alias", () => {
    const key = "agent-" + "a".repeat(32);
    expect(sharedRouteId(key)).toBe(key);
    expect(sharedRouteId("host-" + "b".repeat(32))).toBe(
      "host-" + "b".repeat(32),
    );
    expect(sharedRouteId("0f3a9c")).toBe("shared-0f3a9c");
    expect(shareKeyOfRouteId("shared-0f3a9c")).toBe("0f3a9c");
    expect(shareKeyOfRouteId(key)).toBe(key);
  });

  it("names the owner by display name, then email, then a placeholder", () => {
    expect(ownerLabel(sharedWorkspace())).toBe("owner@acme.example");
    expect(
      ownerLabel(
        sharedWorkspace({
          owner: {
            user_id: "o",
            email: "e@x",
            display_name: "Owen",
            profile_picture_url: null,
          },
        }),
      ),
    ).toBe("Owen");
    expect(
      ownerLabel(
        sharedWorkspace({
          owner: {
            user_id: "o",
            email: null,
            display_name: null,
            profile_picture_url: null,
          },
        }),
      ),
    ).toBe("someone");
  });

  it("says who shared a workspace by name and verified email, since its owner chooses its name", () => {
    const sharedBy = (display_name: string | null, email: string | null) =>
      sharedWorkspaceOwnerNote(
        sharedWorkspace({ owner: { user_id: "o", email, display_name, profile_picture_url: null } }),
      );
    expect(sharedBy("Owen", "owen@acme.example")).toBe("Owen (owen@acme.example) shared this workspace with you.");
    expect(sharedBy(null, "owen@acme.example")).toBe("owen@acme.example shared this workspace with you.");
    expect(sharedBy("owen@acme.example", "owen@acme.example")).toBe(
      "owen@acme.example shared this workspace with you.",
    );
    expect(sharedBy("Owen", null)).toBe("Owen shared this workspace with you.");
    expect(sharedBy(null, null)).toBe("Someone else shared this workspace with you.");
  });

  it("says a pasted link's workspace is someone else's and names nobody", () => {
    expect(sharedWorkspaceOwnerNote(sharedWorkspace({ is_manual: true }))).toBe(
      "This workspace is someone else's: it came from a link you pasted, which names nobody.",
    );
  });

  it("says whose a workspace is only for one someone else shared", () => {
    const [owned] = workspacesMessage().workspaces;
    expect(askedWorkspaceOwnerNote(sharedWorkspaceEntry())).toBe("owner@acme.example shared this workspace with you.");
    expect(askedWorkspaceOwnerNote(owned ?? null)).toBeNull();
    expect(askedWorkspaceOwnerNote(null)).toBeNull();
  });

  it("reads the status, the verdict, and the liveness for the tile", () => {
    expect(statusLabel(sharedWorkspace())).toBe("Invitation");
    expect(statusLabel(sharedWorkspace({ status: "accepted" }))).toBe("Accepted");
    expect(statusLabel(sharedWorkspace({ status: "declined" }))).toBe("Declined");
    expect(statusLabel(sharedWorkspace({ status: "something-new" }))).toBe("Shared");
    expect(statusLabel(sharedWorkspace({ is_manual: true }))).toBe("Pasted link");
    expect(verdictLabel(sharedWorkspace())).toBeNull();
    expect(verdictLabel(sharedWorkspace({ verdict: "admitted" }))).toBeNull();
    expect(verdictLabel(sharedWorkspace({ verdict: "refused" }))).toBe(
      "No longer shared with you",
    );
    expect(verdictLabel(sharedWorkspace({ verdict: "misconfigured" }))).toBe(
      "The owner's sharing is misconfigured",
    );
    expect(verdictLabel(sharedWorkspace({ verdict: "offline" }))).toBe(
      "Could not reach the workspace",
    );
    const now = Date.parse("2026-11-04T10:00:00+00:00");
    expect(isShareLive(sharedWorkspace(), now)).toBeNull();
    expect(
      isShareLive(sharedWorkspace({ last_seen_at: "2026-11-04T09:50:00+00:00" }), now),
    ).toBe(true);
    expect(
      isShareLive(sharedWorkspace({ last_seen_at: "2026-11-04T08:00:00+00:00" }), now),
    ).toBe(false);
    expect(isShareLive(sharedWorkspace({ last_seen_at: "not a time" }), now)).toBeNull();
  });

  it("opens the shell first, else the first target with a link, else nothing", () => {
    expect(primaryLink(sharedWorkspace())).toBe(`https://shell-1.${DOMAIN}/`);
    const appOnly = sharedWorkspace({
      targets: [
        {
          app: "notes",
          display_name: "Notes",
          link: `https://notes-1.${DOMAIN}/`,
          granted_via: "user",
        },
      ],
    });
    expect(primaryLink(appOnly)).toBe(`https://notes-1.${DOMAIN}/`);
    expect(
      primaryLink(
        sharedWorkspace({
          targets: [
            {
              app: "system_interface",
              display_name: null,
              link: null,
              granted_via: "user",
            },
          ],
        }),
      ),
    ).toBeNull();
  });

  it("matches a frame host to the share whose domain it is under", () => {
    const shared = sharedWorkspaceEntry();
    const owned = entry({ id: "agent-" + "2".repeat(32) });
    expect(isHostOfShare(`shell-1.${DOMAIN}`, sharedWorkspace())).toBe(true);
    expect(isHostOfShare(DOMAIN.toUpperCase(), sharedWorkspace())).toBe(true);
    expect(isHostOfShare(`evil-${DOMAIN}`, sharedWorkspace())).toBe(false);
    expect(sharedEntryForHost([owned, shared], `notes-1.${DOMAIN}`)).toBe(
      shared,
    );
    expect(
      sharedEntryForHost([owned, shared], "agent-abc.localhost"),
    ).toBeNull();
  });
});

describe("sharedWithMeApi", () => {
  it("asks as the account it is given, and answers the open plan", async () => {
    const share = sharedWorkspace();
    const notesLink = `https://notes-1.${DOMAIN}/`;
    const redeem = "https://accounts.example/accounts/session?code=c0de";
    const servers = new SharedWithMeServers({
      accountId: "u",
      shares: [share],
      redeemUrl: redeem,
    });
    const urls: string[] = [];
    vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
      urls.push(url);
      return servers.answer(url, init) ?? new Response("", { status: 404 });
    });

    const plan = await sharedWithMeApi.open("u", share.share_key, "notes");

    expect(plan).toEqual({
      share_key: share.share_key,
      host_id: share.host_id,
      link: notesLink,
      redeem_url: redeem,
      status: "accepted",
    });
    // The open accepted the invitation, and the frame is signed in on its way to the app's link.
    expect(servers.changes()).toEqual([responseTo(share.host_id)]);
    expect(servers.handoffLinks).toEqual([notesLink]);
    expect(
      urls.every(
        (url) =>
          url.startsWith("/ui/api/passthrough/connector/u/") ||
          url.endsWith("?account=u"),
      ),
    ).toBe(true);
  });

  it("raises a typed error carrying the connector's code when it refuses a response", async () => {
    const share = sharedWorkspace();
    const servers = new SharedWithMeServers({ accountId: "u", shares: [share] });
    servers.intercept = (line) =>
      line === responseTo(share.host_id)
        ? forwardedResponse({ detail: { code: "already_reported", message: "Already reported" } }, 409)
        : null;
    vi.stubGlobal(
      "fetch",
      async (url: string, init?: RequestInit) => servers.answer(url, init) ?? new Response("", { status: 404 }),
    );

    const declined = sharedWithMeApi.decline("u", share.share_key);

    await expect(declined).rejects.toBeInstanceOf(SharedWithMeError);
    await expect(declined).rejects.toMatchObject({
      message: "Already reported",
      code: "already_reported",
      status: 409,
    });
    expect(servers.count(responseTo(share.host_id))).toBe(1);
  });

  it("raises a typed error in the listing's words when what is shared cannot be read, and in its own for no answer", async () => {
    vi.stubGlobal("fetch", async () => new Response("Internal Server Error", { status: 500 }));
    await expect(sharedWithMeApi.retry("u", "k")).rejects.toMatchObject({
      name: "SharedWithMeError",
      message:
        "Could not fetch what is shared with you; the last listing is kept",
      code: null,
      status: 500,
    });

    vi.stubGlobal("fetch", async () => {
      throw new TypeError("Failed to fetch");
    });
    await expect(sharedWithMeApi.retry("u", "k")).rejects.toMatchObject({
      name: "SharedWithMeError",
      message: "Imbue Studio didn't respond. Try again in a moment.",
      code: null,
      status: 0,
    });
  });

  it("refuses a call under the device's own account, which has no connector to ask, as an account not signed in", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    await expect(sharedWithMeApi.refresh("local")).rejects.toMatchObject({
      message: "The window's account is not signed in here",
      code: "account_not_signed_in",
      status: 409,
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("names the refusals a code stands for, and otherwise shows the error's own message", () => {
    expect(sharedActionErrorMessage(new SharedWithMeError("x", "already_reported", 409))).toBe(
      "You reported this share; a report cannot be undone.",
    );
    expect(sharedActionErrorMessage(new SharedWithMeError("x", "rate_limited", 429))).toBe(
      "Too many reports today; try again tomorrow.",
    );
    expect(sharedActionErrorMessage(new SharedWithMeError("no address yet", "no_link", 409))).toBe(
      "no address yet",
    );
    expect(sharedActionErrorMessage(new Error("offline"))).toBe("offline");
    expect(sharedActionErrorMessage("plain")).toBe("plain");
  });
});

describe("the home page's reading of a shared row", () => {
  const appTarget = { app: "notes", display_name: "Notes", link: "https://notes-1.ws.example/", granted_via: "user" };

  it("reads a share with a shell target as a workspace and one without as apps", () => {
    expect(isWorkspaceShare(sharedWorkspace())).toBe(true);
    expect(isWorkspaceShare(sharedWorkspace({ targets: [appTarget] }))).toBe(false);
  });

  it("reads a pasted link by its label: the shell's label is a workspace, any other an app named without its suffix", () => {
    expect(pastedLinkLabel("https://system-interface-k3j9x2ab.ws.example/x")).toBe("system-interface-k3j9x2ab");
    expect(pastedLinkLabel("not a link")).toBeNull();
    expect(isShellLabel("system-interface-k3j9x2ab")).toBe(true);
    expect(isShellLabel("system_interface-k3j9x2ab")).toBe(true);
    expect(isShellLabel("reading-list-k3j9x2ab")).toBe(false);
    expect(pastedLinkAppName("reading-list-k3j9x2ab")).toBe("reading-list");
    expect(pastedLinkAppName("short")).toBe("short");
    const shellLink = sharedWorkspace({
      is_manual: true,
      targets: [{ ...appTarget, app: "system_interface", link: "https://system_interface-aaaaaaaa.ws.example/" }],
    });
    const appLink = sharedWorkspace({
      is_manual: true,
      targets: [{ ...appTarget, app: "system_interface", link: "https://reading-list-k3j9x2ab.ws.example/" }],
    });
    expect(isWorkspaceShare(shellLink)).toBe(true);
    expect(isWorkspaceShare(appLink)).toBe(false);
    const [app] = sharedAppsOf(sharedWorkspaceEntry({ ...appLink }));
    expect(app.name).toBe("reading-list");
  });

  it("sorts a listed share by its status into invitations, declined ones, and the rest; a pasted link is never one", () => {
    expect(isInvitation(sharedWorkspace())).toBe(true);
    expect(isDeclinedInvitation(sharedWorkspace({ status: "declined" }))).toBe(true);
    expect(isInvitation(sharedWorkspace({ status: "accepted" }))).toBe(false);
    expect(isInvitation(sharedWorkspace({ is_manual: true }))).toBe(false);
    expect(isDeclinedInvitation(sharedWorkspace({ is_manual: true, status: "declined" }))).toBe(false);
  });

  it("lists an app share's targets as apps named by their display name, else their app name", () => {
    const entry = sharedWorkspaceEntry({ targets: [appTarget, { ...appTarget, app: "crm", display_name: null, link: null }] });
    expect(sharedAppsOf(entry).map((app) => [app.name, app.target.app])).toEqual([
      ["Notes", "notes"],
      ["crm", "crm"],
    ]);
  });

  it("lists no app of a workspace share, not even one a grant also names in its own right", () => {
    const shell = sharedWorkspace().targets[0];
    const covered = { ...appTarget, app: "crm", display_name: "CRM", is_granted_as_app: false };
    const granted = { ...appTarget, is_granted_as_app: true };
    expect(sharedAppsOf(sharedWorkspaceEntry({ targets: [shell, covered] }))).toEqual([]);
    expect(sharedAppsOf(sharedWorkspaceEntry({ targets: [shell, covered, granted] }))).toEqual([]);
    expect(sharedAppsOf(sharedWorkspaceEntry({ targets: [granted] })).map((app) => app.name)).toEqual(["Notes"]);
  });

  it("opens the shell target as the whole workspace and any other by its app, and offers Retry offline or after a verdict", () => {
    expect(openTargetApp({ ...appTarget, app: "system_interface" })).toBeNull();
    expect(openTargetApp(appTarget)).toBe("notes");
    expect(isRetryOffered(sharedWorkspace(), false)).toBe(false);
    expect(isRetryOffered(sharedWorkspace(), true)).toBe(true);
    expect(isRetryOffered(sharedWorkspace({ verdict: "admitted" }), false)).toBe(false);
    expect(isRetryOffered(sharedWorkspace({ verdict: "refused" }), false)).toBe(true);
  });

  it("opens a share by its shell when linked, else its first linked target, else its first target", () => {
    expect(primaryTarget(sharedWorkspace())?.app).toBe("system_interface");
    const unlinkedShell = sharedWorkspace({
      targets: [{ ...appTarget, app: "system_interface", link: null }, appTarget],
    });
    expect(primaryTarget(unlinkedShell)?.app).toBe("notes");
    expect(primaryTarget(sharedWorkspace({ targets: [{ ...appTarget, link: null }] }))?.app).toBe("notes");
    expect(primaryTarget(sharedWorkspace({ targets: [] }))).toBeNull();
  });

  it("sorts the shared rows onto the home page's tabs, invitations newest first, owned rows left out", () => {
    const keyOf = (digit: string) => "agent-" + digit.repeat(32);
    const share = (digit: string, overrides: Partial<UiSharedWorkspace>) =>
      sharedWorkspaceEntry({ share_key: keyOf(digit), ...overrides });
    const rows = homeSharedRows(
      [
        workspacesMessage().workspaces[0],
        share("1", { latest_grant_at: "2026-11-01T09:00:00+00:00" }),
        share("3", { status: "declined" }),
        share("5", { status: "accepted" }),
        share("2", { latest_grant_at: "2026-11-05T09:00:00+00:00" }),
        share("4", { status: "declined" }),
        share("6", { status: "accepted", targets: [appTarget] }),
      ],
      new Set([keyOf("3")]),
    );
    const keysOf = (entries: readonly { share: { share_key: string } }[]) => entries.map((entry) => entry.share.share_key);

    expect(keysOf(rows.invitations)).toEqual([keyOf("2"), keyOf("1")]);
    expect(keysOf(rows.pendingDeclined)).toEqual([keyOf("3")]);
    expect(keysOf(rows.settledDeclined)).toEqual([keyOf("4")]);
    expect(keysOf(rows.workspaceShares)).toEqual([keyOf("5")]);
    expect(rows.sharedApps.map((app) => [app.share.share_key, app.name])).toEqual([[keyOf("6"), "Notes"]]);
  });

  it("lists no app of a workspace shared whole, even one granted in its own right, and lists it again once only the app is shared", () => {
    const shell = sharedWorkspace().targets[0];
    const granted = { ...appTarget, is_granted_as_app: true };
    const whole = homeSharedRows([sharedWorkspaceEntry({ status: "accepted", targets: [shell, granted] })], new Set());
    expect(whole.workspaceShares).toHaveLength(1);
    expect(whole.sharedApps).toEqual([]);

    const appAlone = homeSharedRows([sharedWorkspaceEntry({ status: "accepted", targets: [granted] })], new Set());
    expect(appAlone.workspaceShares).toEqual([]);
    expect(appAlone.sharedApps.map((app) => app.name)).toEqual(["Notes"]);
  });

  it("labels a time relative to now, down to the day, and nothing for a missing one", () => {
    const now = Date.parse("2026-11-11T12:00:00Z");
    expect(relativeTimeLabel("2026-11-11T11:59:40Z", now)).toBe("just now");
    expect(relativeTimeLabel("2026-11-11T11:35:00Z", now)).toBe("25m ago");
    expect(relativeTimeLabel("2026-11-11T09:00:00Z", now)).toBe("3h ago");
    expect(relativeTimeLabel("2026-11-08T12:00:00Z", now)).toBe("3d ago");
    expect(relativeTimeLabel("2026-10-01T12:00:00Z", now)).toBe(new Date(Date.parse("2026-10-01T12:00:00Z")).toLocaleDateString());
    expect(relativeTimeLabel("", now)).toBe("");
    expect(relativeTimeLabel("nonsense", now)).toBe("");
  });
});
