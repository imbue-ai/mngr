// @vitest-environment jsdom
//
// Mounted under the real router: what is under test is the route table's own
// redirects, which only m.route resolves. The redirect each one asks for is
// recorded rather than followed, so a case ends at the redirect it is about
// and Settings (with everything that page loads) is never mounted.
import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests, registerAppContext } from "./app-context";
import { createEmptyStores } from "./models/boot";
import * as current from "./platform/current";
import { getPlatform } from "./platform/current";
import { mountRouter } from "./router";
import { settle, withoutComputer } from "./testing";
import { ShellState } from "./views/shell/shell-state";

const AGENT = "agent-ab12";

let root: HTMLElement | null = null;

function unmountRouter(): void {
  if (root === null) return;
  m.mount(root, null);
  root.remove();
  root = null;
}

afterEach(async () => {
  await settle();
  unmountRouter();
  clearAppContextForTests();
  vi.restoreAllMocks();
});

/** Arrive at `url` cold, as a reload or a link from outside the app does, and answer every route the router then
 * asked for. */
async function redirectsFrom(url: string, accountId = "local"): Promise<unknown[][]> {
  unmountRouter();
  const stores = createEmptyStores();
  const shell = new ShellState(stores);
  shell.accountId = accountId;
  // A path that is no route is drawn, as the page that says so, and a page reads the app's context.
  registerAppContext({ stores, shell });
  const routeSet = vi.spyOn(m.route, "set").mockImplementation(() => undefined);
  routeSet.mockClear();
  window.history.replaceState(null, "", url);
  root = document.createElement("div");
  document.body.appendChild(root);
  mountRouter(root, shell);
  await settle();
  return [...routeSet.mock.calls];
}

/** The one redirect an arrival at `url` asks for: into Settings, replacing the arrival's history entry. */
async function settingsRedirectFrom(url: string): Promise<Record<string, string>> {
  const calls = await redirectsFrom(url);
  expect(calls, url).toHaveLength(1);
  const [path, query, options] = calls[0];
  expect(path, url).toBe("/settings");
  expect(options, url).toEqual({ replace: true });
  return query as Record<string, string>;
}

describe("the old accounts page's URL", () => {
  it("lands on Settings' Account tab", async () => {
    expect(await settingsRedirectFrom("/accounts")).toEqual({ tab: "account" });
  });

  it("keeps the query it arrived with, so the window stays on its account", async () => {
    expect(await settingsRedirectFrom("/accounts?account=user-1")).toEqual({ account: "user-1", tab: "account" });
  });

  it("lands on Account whatever tab the arrival's own query names", async () => {
    expect(await settingsRedirectFrom("/accounts?tab=studio")).toEqual({ tab: "account" });
  });
});

describe("the workspace options URL", () => {
  const ON_WORKSPACE = { workspace: AGENT, tab: "workspace" };

  it("lands the settings tab on its group of the workspace's settings", async () => {
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/options?tab=settings&group=general`)).toEqual({
      ...ON_WORKSPACE,
      group: "general",
    });
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/options?tab=settings&group=backup`)).toEqual({
      ...ON_WORKSPACE,
      group: "backup",
    });
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/options?tab=settings&group=updates`)).toEqual({
      ...ON_WORKSPACE,
      group: "updates",
    });
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/options?tab=settings`)).toEqual({
      ...ON_WORKSPACE,
      group: "general",
    });
  });

  it("lands the settings tab's Account group on General at its Owner section", async () => {
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/options?tab=settings&group=account`)).toEqual({
      ...ON_WORKSPACE,
      group: "general",
      focus: "owner",
    });
  });

  it("lands the permissions tab on Permissions at its section", async () => {
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/options?tab=permissions&section=waiting`)).toEqual({
      ...ON_WORKSPACE,
      group: "permissions",
      perm_section: "waiting",
    });
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/options?tab=permissions`)).toEqual({
      ...ON_WORKSPACE,
      group: "permissions",
    });
  });

  it("lands the share tab on Sharing at its target", async () => {
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/options?tab=share&target=web`)).toEqual({
      ...ON_WORKSPACE,
      group: "sharing",
      share_target: "web",
    });
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/options?tab=share`)).toEqual({
      ...ON_WORKSPACE,
      group: "sharing",
    });
  });

  it("lands on Sharing with no tab, as the options panel opened on Share", async () => {
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/options`)).toEqual({ ...ON_WORKSPACE, group: "sharing" });
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/options?tab=nonsense`)).toEqual({
      ...ON_WORKSPACE,
      group: "sharing",
    });
  });

  it("floats Settings over the workspace by the coordinate the URL carried, a host id included", async () => {
    // A session saved before the agent id was known restores through the host coordinate.
    expect(await settingsRedirectFrom("/workspace/host-99aa/options?tab=settings&group=backup")).toEqual({
      workspace: "host-99aa",
      tab: "workspace",
      group: "backup",
    });
  });
});

describe("the older workspace settings URL", () => {
  const ON_WORKSPACE = { workspace: AGENT, tab: "workspace" };

  it("lands on the workspace's General settings", async () => {
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/settings`)).toEqual({ ...ON_WORKSPACE, group: "general" });
  });

  it("lands on the group it names, the Account group at General's Owner section", async () => {
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/settings?group=updates`)).toEqual({
      ...ON_WORKSPACE,
      group: "updates",
    });
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/settings?group=account`)).toEqual({
      ...ON_WORKSPACE,
      group: "general",
      focus: "owner",
    });
  });

  it("is always the settings tab's redirect, whatever tab its query names", async () => {
    expect(await settingsRedirectFrom(`/workspace/${AGENT}/settings?tab=share&target=web&group=backup`)).toEqual({
      ...ON_WORKSPACE,
      group: "backup",
    });
  });
});

describe("the path the routes are under", () => {
  it("is the one the platform's page is served at", async () => {
    const platform = getPlatform();
    const prefixed = Object.create(platform, { routePrefix: { value: "/web" } }) as typeof platform;
    vi.spyOn(current, "getPlatform").mockReturnValue(prefixed);

    // A hub page's bare spelling is sent on to the window's account's hub: the path beneath the base is what
    // was resolved, and the route the router is asked for names no base.
    expect(await redirectsFrom("/web/create?git_url=https://example.com/r.git", "user-1")).toEqual([
      ["/account/user-1/create?git_url=https://example.com/r.git", undefined, { replace: true }],
    ]);
    expect(m.route.prefix).toBe("/web");
  });

  it("is the root on a platform served there", async () => {
    await redirectsFrom("/accounts");

    expect(m.route.prefix).toBe("");
  });
});

describe("the routes beside the redirects", () => {
  it("has no template page where a create names no repository", async () => {
    expect(await redirectsFrom("/create/template?git_url=https://example.com/r.git", "user-1")).toEqual([
      ["/account/user-1/create/template?git_url=https://example.com/r.git", undefined, { replace: true }],
    ]);

    vi.spyOn(current, "getPlatform").mockReturnValue(withoutComputer(getPlatform()));
    expect(await redirectsFrom("/create/template?git_url=https://example.com/r.git", "user-1")).toEqual([]);
    // The plain create form is still a page there.
    expect(await redirectsFrom("/create", "user-1")).toEqual([
      ["/account/user-1/create", undefined, { replace: true }],
    ]);
  });

  it("has the report form wherever a bug report can be filed, with or without a computer", async () => {
    const withoutBugReports = withoutComputer(getPlatform());
    vi.spyOn(current, "getPlatform").mockReturnValue(withoutBugReports);
    await redirectsFrom("/help", "user-1");
    expect(root?.querySelector("#help-description")).toBeNull();
    expect(root?.textContent).toContain("Page not found");

    vi.spyOn(current, "getPlatform").mockReturnValue(withoutComputer(getPlatform(), { hasBugReports: true }));
    await redirectsFrom("/help", "user-1");
    expect(root?.querySelector("#help-description")).not.toBeNull();
    expect(root?.textContent).not.toContain("Page not found");
  });

  it("lands a hub address that names another account on the open account's, where one account is all the page shows", async () => {
    vi.spyOn(current, "getPlatform").mockReturnValue(withoutComputer(getPlatform()));

    expect(await redirectsFrom("/account/user-2/workspaces/shared?from=mail", "user-1")).toEqual([
      ["/account/user-1/workspaces/shared?from=mail", undefined, { replace: true }],
    ]);
  });

  it("lands the address a sign-out passes through on the account's home page, for a page that is signed in after all", async () => {
    expect(await redirectsFrom("/signed-out", "user-1")).toEqual([
      ["/account/user-1/", undefined, { replace: true }],
    ]);
  });

  it("lands a bare hub spelling on the window's account's hub, query intact", async () => {
    expect(await redirectsFrom("/create?git_url=https://example.com/r.git", "user-1")).toEqual([
      ["/account/user-1/create?git_url=https://example.com/r.git", undefined, { replace: true }],
    ]);
  });
});
