import { describe, expect, it } from "vitest";
import {
  accentSourceForRoute,
  accountHubRoute,
  accountIdFromHubPath,
  classifyRoute,
  hubPagePath,
  isAccountId,
  isHubPage,
  isAppOverlayPath,
  isTitlebarPopupRoutePath,
  overlayBehindWorkspaceId,
  popoutFromPath,
  SETTINGS_PATH,
  workspaceDisplayIdFromPath,
  workspacePageIdFromPath,
} from "./classify";
import { parseWorkspaceIdFromUrl } from "../../router";

describe("classifyRoute", () => {
  it("classifies the content surface as a workspace context", () => {
    const context = classifyRoute("/workspace/agent-ab12");
    expect(context.kind).toBe("workspace");
    expect(context.workspaceAnyId).toBe("agent-ab12");
    const hostScoped = classifyRoute("/workspace/host-99aa");
    expect(hostScoped.kind).toBe("workspace");
    expect(hostScoped.workspaceAnyId).toBe("host-99aa");
  });

  it("gives the backups sub-page its workspace's context", () => {
    expect(classifyRoute("/workspace/agent-ab12/backups")).toEqual({
      kind: "workspace",
      workspaceAnyId: "agent-ab12",
      pageLabel: "",
    });
  });

  it("gives the legacy options and settings spellings no workspace context: they only redirect into Settings", () => {
    expect(classifyRoute("/workspace/agent-ab12/options", "tab=permissions").kind).toBe("home");
    expect(classifyRoute("/workspace/agent-ab12/settings").kind).toBe("home");
    expect(accentSourceForRoute("/workspace/agent-ab12/options")).toBeNull();
  });

  it("labels hub pages like the legacy chrome", () => {
    expect(classifyRoute("/create")).toMatchObject({
      kind: "page",
      pageLabel: "New workspace",
    });
    // A creation page wears its in-flight attempt's frame: the attempt id is
    // the coordinate the titlebar names and paints from.
    expect(classifyRoute("/creating/create-attempt-ff00")).toMatchObject({
      kind: "creating",
      workspaceAnyId: "create-attempt-ff00",
    });
    expect(accentSourceForRoute("/creating/create-attempt-ff00")).toBe("create-attempt-ff00");
    // A creating path that names something other than an attempt stays a page.
    expect(classifyRoute("/creating/agent-ff00").kind).toBe("page");
    // Template over a machine is that machine's modal; standalone it is a
    // plain New workspace page (until it redirects to the create form).
    expect(classifyRoute("/create/template")).toMatchObject({
      kind: "page",
      pageLabel: "New workspace",
    });
    expect(
      classifyRoute("/create/template", "workspace=agent-ab12"),
    ).toMatchObject({
      kind: "workspace",
      workspaceAnyId: "agent-ab12",
    });
    expect(classifyRoute("/workspaces/destroyed").pageLabel).toBe(
      "Recently destroyed",
    );
    expect(classifyRoute("/workspaces/shared").pageLabel).toBe(
      "Shared workspaces",
    );
    expect(classifyRoute("/start").kind).toBe("start");
    expect(classifyRoute("/").kind).toBe("home");
    expect(classifyRoute("/definitely/unknown").kind).toBe("home");
  });

  it("treats app modals as their opener's context, not a standalone page", () => {
    // Settings / Get help / inbox opened from Home -> home context.
    expect(classifyRoute("/settings").kind).toBe("home");
    expect(classifyRoute("/help").kind).toBe("home");
    expect(classifyRoute("/inbox").kind).toBe("home");
    // Settings / Get help / the inbox opened over a workspace keep that workspace's context + accent.
    expect(classifyRoute("/settings", "tab=workspace&workspace=agent-ab12")).toMatchObject({
      kind: "workspace",
      workspaceAnyId: "agent-ab12",
    });
    expect(accentSourceForRoute("/settings", "workspace=agent-ab12")).toBe("agent-ab12");
    // The picked workspace is not the one on screen, so it lends neither context nor accent.
    expect(classifyRoute("/settings", "tab=workspace&settings_workspace=agent-ab12").kind).toBe("home");
    expect(accentSourceForRoute("/settings", "settings_workspace=agent-ab12")).toBeNull();
    expect(classifyRoute("/help", "workspace=agent-ab12")).toMatchObject({
      kind: "workspace",
      workspaceAnyId: "agent-ab12",
    });
    expect(classifyRoute("/inbox", "workspace=agent-ab12")).toMatchObject({
      kind: "workspace",
      workspaceAnyId: "agent-ab12",
    });
    expect(accentSourceForRoute("/help", "workspace=agent-ab12")).toBe(
      "agent-ab12",
    );
    expect(accentSourceForRoute("/inbox", "workspace=agent-ab12")).toBe(
      "agent-ab12",
    );
    // The AI-keys mint dialog floats over the machine that opened it (a
    // host-scoped ?workspace), keeping that machine's context + accent; opened
    // without one it floats over Home.
    expect(
      classifyRoute("/settings/ai-keys", "workspace=host-99aa"),
    ).toMatchObject({
      kind: "workspace",
      workspaceAnyId: "host-99aa",
    });
    expect(
      accentSourceForRoute("/settings/ai-keys", "workspace=host-99aa"),
    ).toBe("host-99aa");
    expect(classifyRoute("/settings/ai-keys").kind).toBe("home");
  });

  it("keeps the workspace accent on destroying and recovery routes", () => {
    expect(accentSourceForRoute("/destroying/agent-ab12")).toBe("agent-ab12");
    expect(accentSourceForRoute("/agents/host-cd34/recovery")).toBe(
      "host-cd34",
    );
    expect(accentSourceForRoute("/settings")).toBeNull();
  });
});

describe("app overlay routing", () => {
  it("flags the app modal routes", () => {
    expect(SETTINGS_PATH).toBe("/settings");
    expect(isAppOverlayPath(SETTINGS_PATH)).toBe(true);
    expect(isAppOverlayPath("/help")).toBe(true);
    expect(isAppOverlayPath("/inbox")).toBe(true);
    // The notification feed is a state-keyed popover, not a route.
    expect(isAppOverlayPath("/notifications")).toBe(false);
    expect(isAppOverlayPath("/settings/ai-keys")).toBe(true);
    expect(isAppOverlayPath("/workspace/agent-ab12")).toBe(false);
    // The legacy accounts URL is a redirect into Settings' Accounts tab, not an overlay.
    expect(isAppOverlayPath("/accounts")).toBe(false);
  });

  it("counts only Settings and Get help as the bar's routed flyouts", () => {
    expect(isTitlebarPopupRoutePath("/settings")).toBe(true);
    expect(isTitlebarPopupRoutePath("/help")).toBe(true);
    // Centered cards: they float, but hang from no bar button.
    expect(isTitlebarPopupRoutePath("/inbox")).toBe(false);
    expect(isTitlebarPopupRoutePath("/settings/ai-keys")).toBe(false);
    expect(isTitlebarPopupRoutePath("/workspace/agent-ab12")).toBe(false);
    expect(isTitlebarPopupRoutePath("/workspace/agent-ab12/options")).toBe(false);
    expect(isTitlebarPopupRoutePath("/accounts")).toBe(false);
  });

  it("reads the workspace behind Settings, /help, /inbox, the template modal, and AI-keys from ?workspace only", () => {
    expect(overlayBehindWorkspaceId("/help", "workspace=agent-ab12")).toBe(
      "agent-ab12",
    );
    expect(overlayBehindWorkspaceId("/help", "workspace=host-99aa")).toBe(
      "host-99aa",
    );
    expect(overlayBehindWorkspaceId("/help", "")).toBeNull();
    expect(overlayBehindWorkspaceId("/help", "workspace=not-an-id")).toBeNull();
    // The request popup floats over the workspace it was opened from, or Home.
    expect(overlayBehindWorkspaceId("/inbox", "workspace=agent-ab12")).toBe(
      "agent-ab12",
    );
    expect(overlayBehindWorkspaceId("/inbox", "")).toBeNull();
    // The New workspace template stepper floats over the machine it was opened
    // from; with none it redirects to the create form (no behind-workspace).
    expect(
      overlayBehindWorkspaceId("/create/template", "workspace=agent-ab12"),
    ).toBe("agent-ab12");
    expect(overlayBehindWorkspaceId("/create/template", "")).toBeNull();
    // The stepper is a hub page: the route it is actually opened on carries the account.
    expect(
      overlayBehindWorkspaceId(
        "/account/local/create/template",
        "workspace=agent-ab12",
      ),
    ).toBe("agent-ab12");
    // The AI-keys mint dialog floats over the machine that opened it, keyed by
    // that machine's HOST id (the mint endpoint resolves the account from it).
    expect(
      overlayBehindWorkspaceId("/settings/ai-keys", "workspace=host-99aa"),
    ).toBe("host-99aa");
    expect(overlayBehindWorkspaceId("/settings/ai-keys", "")).toBeNull();
    // Settings floats over the workspace it was opened from, which is not the one it has picked.
    expect(overlayBehindWorkspaceId("/settings", "tab=workspace&workspace=agent-ab12")).toBe("agent-ab12");
    expect(
      overlayBehindWorkspaceId("/settings", "tab=workspace&workspace=agent-ab12&settings_workspace=agent-cd34"),
    ).toBe("agent-ab12");
    expect(overlayBehindWorkspaceId("/settings", "tab=workspace&settings_workspace=agent-cd34")).toBeNull();
    expect(overlayBehindWorkspaceId("/settings", "")).toBeNull();
    // A route that is not a floating one names nothing, whatever its query says.
    expect(overlayBehindWorkspaceId("/accounts", "workspace=agent-ab12")).toBeNull();
    expect(overlayBehindWorkspaceId("/workspace/agent-cd34", "workspace=agent-ab12")).toBeNull();
  });
});

describe("the workspace route matchers", () => {
  it("names the workspace on display for the bare surface route only", () => {
    expect(workspaceDisplayIdFromPath("/workspace/agent-ab12")).toBe("agent-ab12");
    expect(workspaceDisplayIdFromPath("/workspace/host-99aa")).toBe("host-99aa");
    expect(workspaceDisplayIdFromPath("/workspace/host-99aa/options")).toBeNull();
    expect(workspaceDisplayIdFromPath("/workspace/agent-ab12/settings")).toBeNull();
    expect(workspaceDisplayIdFromPath("/workspace/agent-ab12/backups")).toBeNull();
    expect(workspaceDisplayIdFromPath("/")).toBeNull();
    // Settings names the workspace it floats over in its query, never in its path.
    expect(workspaceDisplayIdFromPath("/settings")).toBeNull();
  });

  it("names the workspace of every one of its pages, sub-pages included", () => {
    expect(workspacePageIdFromPath("/workspace/agent-ab12")).toBe("agent-ab12");
    expect(workspacePageIdFromPath("/workspace/host-99aa/options")).toBe(
      "host-99aa",
    );
    expect(workspacePageIdFromPath("/workspace/agent-ab12/settings")).toBe(
      "agent-ab12",
    );
    expect(workspacePageIdFromPath("/workspace/agent-ab12/backups")).toBe(
      "agent-ab12",
    );
    expect(workspacePageIdFromPath("/workspace/agent-ab12/other")).toBeNull();
    expect(workspacePageIdFromPath("/popout/agent-ab12/win-01")).toBeNull();
  });
});

describe("parseWorkspaceIdFromUrl", () => {
  it("extracts workspace ids (agent- and legacy host-keyed) from origin, goto, and forward-bridge URLs", () => {
    expect(parseWorkspaceIdFromUrl("http://web.host-ab12.localhost:8421/x")).toBe("host-ab12");
    expect(parseWorkspaceIdFromUrl("http://web.agent-cd34.localhost:8421/x")).toBe("agent-cd34");
    expect(parseWorkspaceIdFromUrl("/goto/host-ab12/")).toBe("host-ab12");
    expect(parseWorkspaceIdFromUrl("/forward-bridge?next=%2Fgoto%2Fhost-ab12%2F")).toBe("host-ab12");
    expect(parseWorkspaceIdFromUrl("/forward-bridge?next=%2Fgoto%2Fagent-cd34%2F")).toBe(
      "agent-cd34",
    );
    expect(parseWorkspaceIdFromUrl("/goto/agent-cd34/")).toBe("agent-cd34");
    expect(parseWorkspaceIdFromUrl("/workspace/agent-cd34")).toBe("agent-cd34");
    expect(parseWorkspaceIdFromUrl("/workspace/host-ab12")).toBe("host-ab12");
    // Stale pre-SPA persisted window URL shape still resolves on upgrade.
    expect(parseWorkspaceIdFromUrl("/_chrome?agent=agent-cd34")).toBe(
      "agent-cd34",
    );
    expect(parseWorkspaceIdFromUrl("/settings")).toBeNull();
    expect(
      parseWorkspaceIdFromUrl("http://evil.example/gotoevil/host-ab12/"),
    ).toBeNull();
  });
});

describe("popoutFromPath", () => {
  it("names the workspace and the window of a popout route, and nothing else", () => {
    expect(popoutFromPath("/popout/agent-ab12/win-0123456789abcdef")).toEqual({
      workspaceAnyId: "agent-ab12",
      windowId: "win-0123456789abcdef",
    });
    // A cold-start restore may carry the host-scoped coordinate.
    expect(popoutFromPath("/popout/host-99aa/win-01")?.workspaceAnyId).toBe("host-99aa");
    expect(popoutFromPath("/popout/agent-ab12")).toBeNull();
    expect(popoutFromPath("/popout/agent-ab12/not-a-window")).toBeNull();
    expect(popoutFromPath("/popout/agent-ab12/win-01/more")).toBeNull();
    expect(popoutFromPath("/workspace/agent-ab12")).toBeNull();
  });

  it("gives a popout its workspace's context and accent, but not the surface route's mount", () => {
    const context = classifyRoute("/popout/agent-ab12/win-01");
    expect(context.kind).toBe("workspace");
    expect(context.workspaceAnyId).toBe("agent-ab12");
    expect(accentSourceForRoute("/popout/agent-ab12/win-01")).toBe("agent-ab12");
    // The Shell mounts the popout's surface itself (with the solo window);
    // the plain surface matcher stays strict to /workspace routes.
    expect(workspaceDisplayIdFromPath("/popout/agent-ab12/win-01")).toBeNull();
  });
});

describe("the hub routes' account segment", () => {
  const USER = "3f2a9c1e-5b7d-4a8e-9c0f-1d2e3f4a5b6c";

  it("reads the account off a hub route and nothing else", () => {
    expect(accountIdFromHubPath(`/account/${USER}/`)).toBe(USER);
    expect(accountIdFromHubPath(`/account/${USER}/workspaces/shared`)).toBe(USER);
    expect(accountIdFromHubPath("/account/local")).toBe("local");
    expect(accountIdFromHubPath("/")).toBeNull();
    expect(accountIdFromHubPath("/accounts")).toBeNull();
    expect(accountIdFromHubPath("/workspace/agent-ab12")).toBeNull();
    // A segment that is not an account id names no account.
    expect(accountIdFromHubPath("/account/..%2Fetc/")).toBeNull();
  });

  it("tells an account id (a user id or local) from anything else", () => {
    expect(isAccountId(USER)).toBe(true);
    expect(isAccountId("local")).toBe(true);
    expect(isAccountId("")).toBe(false);
    expect(isAccountId("../etc")).toBe(false);
    expect(isAccountId("-leading-dash")).toBe(false);
    expect(isAccountId("a".repeat(65))).toBe(false);
  });

  it("builds an account's hub routes, the home page with its trailing slash", () => {
    expect(accountHubRoute(USER)).toBe(`/account/${USER}/`);
    expect(accountHubRoute(USER, "/create/template")).toBe(`/account/${USER}/create/template`);
    expect(accountHubRoute("local", "/workspaces/destroyed")).toBe("/account/local/workspaces/destroyed");
    expect(accountHubRoute(USER, "/install")).toBe(`/account/${USER}/install`);
  });

  it("classifies the install page of an App link as a page of the window's account, never as a workspace's modal", () => {
    expect(classifyRoute(`/account/${USER}/install`, "git_url=https%3A%2F%2Fgithub.com%2Fa%2Fb")).toMatchObject({
      kind: "page",
      pageLabel: "Install an app",
    });
    expect(classifyRoute("/install", "workspace=agent-ab12").kind).toBe("page");
    expect(overlayBehindWorkspaceId("/install", "workspace=agent-ab12")).toBeNull();
  });

  it("strips the account off a hub path so every account's pages classify alike", () => {
    expect(hubPagePath(`/account/${USER}/`)).toBe("/");
    expect(hubPagePath(`/account/${USER}`)).toBe("/");
    expect(hubPagePath(`/account/${USER}/create`)).toBe("/create");
    expect(hubPagePath(`/account/${USER}/create/template/`)).toBe("/create/template");
    expect(hubPagePath("/settings")).toBe("/settings");
    expect(hubPagePath("/workspace/agent-ab12")).toBe("/workspace/agent-ab12");
  });

  it("knows the hub pages an account has", () => {
    expect(isHubPage("/")).toBe(true);
    expect(isHubPage("/create")).toBe(true);
    expect(isHubPage("/workspaces/shared")).toBe(true);
    expect(isHubPage("/install")).toBe(true);
    expect(isHubPage("/settings")).toBe(false);
    expect(isHubPage("/create/")).toBe(false);
  });
});

describe("the shared route alias", () => {
  it("accepts a pasted shared link's `shared-<hex>` id wherever a workspace coordinate is accepted", () => {
    expect(workspaceDisplayIdFromPath("/workspace/shared-0f3a9c")).toBe("shared-0f3a9c");
    expect(classifyRoute("/workspace/shared-0f3a9c")).toMatchObject({ kind: "workspace", workspaceAnyId: "shared-0f3a9c" });
    expect(workspaceDisplayIdFromPath("/workspace/other-0f3a9c")).toBeNull();
  });
});
