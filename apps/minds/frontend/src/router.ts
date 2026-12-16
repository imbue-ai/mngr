// The SPA route table: real hub paths (mirroring the legacy Flask routes so
// deep links, Electron session restore, and muscle memory keep working) plus
// /workspace/<id>, the workspace content surface. Every route renders inside the
// persistent Shell; a route change updates the titlebar context, accent, and
// the channel's client_state registration.

import m from "mithril";
import { consumeWebLoginParams, webLogin } from "./models/webLogin";
import { SIGNED_OUT_ROUTE } from "./platform/account/access";
import type { Capabilities } from "./platform/capabilities";
import { getPlatform } from "./platform/current";
import { Shell } from "./views/shell/Shell";
import {
  HUB_PAGES,
  accountHubRoute,
  SETTINGS_PATH,
  isHubPage,
  popoutFromPath,
  recoveryWorkspaceIdFromPath,
  workspaceDisplayIdFromPath,
} from "./views/shell/classify";
import type { HubPage } from "./views/shell/classify";
import type { ShellState } from "./views/shell/shell-state";
import { DevStyleguide } from "./views/pages/DevStyleguide";
import { AiKeysPage } from "./views/pages/AiKeysPage";
import { ConsentPage } from "./views/pages/ConsentPage";
import { CreateTemplatePage } from "./views/pages/CreateTemplatePage";
import { CreatePage } from "./views/pages/CreatePage";
import { CreatingPage } from "./views/pages/CreatingPage";
import { DestroyedWorkspacesPage } from "./views/pages/DestroyedWorkspacesPage";
import { DestroyingPage } from "./views/pages/DestroyingPage";
import { HelpPage } from "./views/pages/HelpPage";
import { InboxPage } from "./views/pages/InboxPage";
import { InstallAppPage } from "./views/pages/InstallAppPage";
import { LandingPage } from "./views/pages/LandingPage";
import { PopoutPage } from "./views/pages/PopoutPage";
import { RecoveryPage } from "./views/pages/RecoveryPage";
import { SettingsPage } from "./views/pages/SettingsPage";
import { SharedLinkPage } from "./views/pages/SharedLinkPage";
import { SharedWorkspacesPage } from "./views/pages/SharedWorkspacesPage";
import { StartPage } from "./views/pages/StartPage";
import { WorkspaceBackupsPage } from "./views/pages/WorkspaceBackupsPage";
import { settingsQueryForLegacyOptions } from "./views/pages/settings/settings-route";
import { RouteError } from "./views/pages/RouteError";

interface RouteEntry {
  path: string;
  component: m.ComponentTypes;
  /** The capability the page needs. On a platform without it the path is no
   * route at all, and lands where any unknown path does. */
  needs?: keyof Capabilities;
  /** The hub page the route shows, for a route under an account. */
  hubPage?: HubPage;
}

// The hub pages, each under an account: /account/<id>/ is that account's home.
const HUB_PAGE_COMPONENTS: Record<HubPage, m.ComponentTypes> = {
  "/": LandingPage,
  "/create": CreatePage,
  "/create/template": CreateTemplatePage,
  "/install": InstallAppPage,
  "/workspaces/destroyed": DestroyedWorkspacesPage,
  "/workspaces/shared": SharedWorkspacesPage,
};

/** The hub pages a platform may lack, by the capability each needs. */
const HUB_PAGE_NEEDS: Partial<Record<HubPage, keyof Capabilities>> = {
  "/create/template": "hasTemplateChoice",
  "/install": "hasTemplateChoice",
};

const ROUTE_ENTRIES: RouteEntry[] = [
  ...HUB_PAGES.map((page) => ({
    path: `/account/:accountId${page === "/" ? "" : page}`,
    component: HUB_PAGE_COMPONENTS[page],
    needs: HUB_PAGE_NEEDS[page],
    hubPage: page,
  })),
  { path: "/creating/:agentId", component: CreatingPage },
  { path: "/settings", component: SettingsPage },
  { path: "/settings/ai-keys", component: AiKeysPage },
  // The workspace content surface (SPA twin of the deleted /_chrome wrapper).
  // Accepts agent- OR host-scoped ids: cold-start restore navigates with a
  // host-scoped id before the snapshot provides the alias mapping.
  { path: "/workspace/:workspaceId", component: LandingPage },
  { path: "/workspace/:agentId/backups", component: WorkspaceBackupsPage },
  // A pulled-out workspace window in a desktop window of its own: the Shell
  // mounts the workspace surface in solo mode under the popout bar.
  { path: "/popout/:workspaceId/:windowId", component: PopoutPage },
  // The request-review popup: an app-overlay route the Shell floats as a
  // centered card, showing one request at a time and never a list.
  { path: "/inbox", component: InboxPage, needs: "hasMachinePermissions" },
  { path: "/destroying/:agentId", component: DestroyingPage },
  { path: "/agents/:agentId/recovery", component: RecoveryPage },
  { path: "/help", component: HelpPage, needs: "hasBugReports" },
  // The invitation email's "Open it in the app" landing (specs/shared-with-me,
  // 4.11): refreshes every signed-in account's listing and lands on the tile.
  { path: "/shared/:hostId", component: SharedLinkPage },
  // The first-run start flow, landed on by Electron's startup router (and the
  // home page's own redirect in plain-browser mode) while onboarding is
  // incomplete and no workspace exists.
  { path: "/start", component: StartPage, needs: "hasComputer" },
  { path: "/consent", component: ConsentPage, needs: "hasComputer" },
  { path: "/_dev/styleguide", component: DevStyleguide },
];

export function mountRouter(root: Element, shell: ShellState): void {
  const resolvers: m.RouteDefs = {};
  const capabilities = getPlatform().capabilities;
  const isOffered = (needs: keyof Capabilities | undefined): boolean => needs === undefined || capabilities[needs];

  // The bare hub spellings (/, /create, ...) land on the window's account's
  // hub, query intact: existing deep links, Electron's home loads, and
  // sessions saved before the account segment all keep working. The window's
  // account is the bootstrap's answer for the served URL (the most recently
  // used account for a bare one).
  for (const page of HUB_PAGES) {
    if (!isOffered(HUB_PAGE_NEEDS[page])) continue;
    resolvers[page] = {
      onmatch(_args, requestedPath) {
        const query = requestedPath.split("?")[1];
        m.route.set(
          accountHubRoute(shell.accountId, page) + (query ? `?${query}` : ""),
          undefined,
          { replace: true },
        );
      },
    };
  }

  // A sign-out on the accounts pages passes through this address, where a page
  // with no session leaves for the page that sign-out would have ended on
  // before any route is drawn. A page that is signed in after all shows the
  // account's home page.
  resolvers[SIGNED_OUT_ROUTE] = {
    onmatch() {
      m.route.set(accountHubRoute(shell.accountId), undefined, { replace: true });
    },
  };

  // The URLs of the Manage Accounts page and the docked workspace options
  // panel, which Settings holds in their place. They were handed out (deep
  // links, restored sessions, workspace templates), so each lands on its
  // place in Settings, replacing its history entry.
  // CLEANUP: see settingsQueryForLegacyOptions for when these can go.
  const queryOf = (requestedPath: string): string => requestedPath.split("?")[1] ?? "";
  resolvers["/accounts"] = {
    onmatch(_args, requestedPath) {
      const query = Object.fromEntries(new URLSearchParams(queryOf(requestedPath)));
      m.route.set(SETTINGS_PATH, { ...query, tab: "account" }, { replace: true });
    },
  };
  resolvers["/workspace/:agentId/options"] = {
    onmatch(args, requestedPath) {
      m.route.set(SETTINGS_PATH, settingsQueryForLegacyOptions(String(args.agentId), queryOf(requestedPath)), {
        replace: true,
      });
    },
  };
  // The older spelling of the options panel's settings tab.
  resolvers["/workspace/:agentId/settings"] = {
    onmatch(args, requestedPath) {
      const legacy = new URLSearchParams(queryOf(requestedPath));
      legacy.set("tab", "settings");
      m.route.set(SETTINGS_PATH, settingsQueryForLegacyOptions(String(args.agentId), legacy.toString()), {
        replace: true,
      });
    },
  };

  const wrap = (component: m.ComponentTypes): m.RouteResolver => ({
    onmatch: () => component,
    render(vnode) {
      const path = shell.currentRoutePath();
      const search = shell.currentRouteSearch();
      // The workspace whose surface this route is. A flyout or modal over a
      // workspace names it in ?workspace= instead, and the Shell keeps that
      // frame mounted at the same position, so opening Settings never tears
      // down and reloads the workspace iframe. A popout keeps its window's
      // workspace surface mounted the same way.
      const workspaceParam =
        workspaceDisplayIdFromPath(path) ?? popoutFromPath(path)?.workspaceAnyId ?? null;
      shell.handleRouteChanged(path, search);
      // The hub page an app-level modal was opened over, for the pages that
      // must stay painted behind it rather than be replaced by Home or by the
      // machine ?workspace= names (see ShellState.pageRouteBehindOverlay). It
      // renders in the same slot the routed page holds, so the page keeps one
      // component instance -- and its polling models -- across the open.
      const pagePath = (shell.pageRouteBehindOverlay ?? "").split("?")[0];
      return m(Shell, {
        shell,
        routePath: path,
        workspaceParam,
        content: vnode,
        // The Home surface a floating route (Settings, Get help) floats
        // over when no workspace is behind it; the router owns page identity.
        homeContent: m(LandingPage),
        behindContent:
          recoveryWorkspaceIdFromPath(pagePath) !== null
            ? m(RecoveryPage)
            : null,
        // Settings, kept mounted behind the request popup opened from it: the
        // same page as the routed one on the Settings route, so the Shell's
        // slot for it keeps one component instance (and its loaded models)
        // across the open.
        settingsContent: shell.settingsRouteBehindOverlay !== null ? m(SettingsPage) : null,
      });
    },
  });

  // Where one account is all the page shows, a hub address that names another
  // account (a link from someone else, the address a sign-out left behind) is
  // the address of the same page of the account that is open.
  const wrapHub = (component: m.ComponentTypes, page: HubPage): m.RouteResolver<{ accountId?: string }> => ({
    render: wrap(component).render,
    onmatch(args, requestedPath) {
      if (capabilities.hasMultipleAccounts || String(args.accountId) === shell.accountId) return component;
      const query = requestedPath.split("?")[1];
      m.route.set(accountHubRoute(shell.accountId, page) + (query ? `?${query}` : ""), undefined, { replace: true });
      return undefined;
    },
  });

  for (const entry of ROUTE_ENTRIES) {
    if (!isOffered(entry.needs)) continue;
    resolvers[entry.path] =
      entry.hubPage === undefined ? wrap(entry.component) : wrapHub(entry.component, entry.hubPage);
  }
  // Genuinely unknown in-app paths render the friendly RouteError surface
  // rather than dead-ending (the SPA twin of the legacy 404 page).
  resolvers["/:notFound..."] = wrap(RouteError);

  // Every route is under the path the platform's page is served at.
  m.route.prefix = getPlatform().routePrefix;
  m.route(root as HTMLElement, accountHubRoute(shell.accountId), resolvers);
}

/** Port of chrome.js's navigateContent for URLs arriving from outside the
 * router (Electron shell-navigate asks, notifications, deeplinks). */
export function navigateExternalUrl(shell: ShellState, url: string): void {
  const workspaceAnyId = parseWorkspaceIdFromUrl(url);
  if (workspaceAnyId !== null) {
    // An OS-notification click deep-links /workspace/<id>?review=<request-id>
    // (or ?chat=<chat-agent-id> for an agent message), and enterWorkspace
    // routes with no query -- so the param must be forwarded here or the
    // click could never open what it names (the shell's route-changed
    // handling consumes it).
    shell.enterWorkspace(workspaceAnyId, deepLinkQueryOf(url));
    return;
  }
  try {
    const parsed = new URL(url, window.location.origin);
    // The Electron shell's auth_required nudge arrives here (not as a page
    // load) when the window is a live SPA: its ``?web-login=1`` must start
    // the sign-in flow now and be stripped from the routed URL, or no modal
    // would open and the leftover param would spuriously restart the flow on
    // the window's next full reload. Mirrors the boot-time consumption in
    // index.ts.
    const webLoginMessage = consumeWebLoginParams(parsed.searchParams);
    if (webLoginMessage !== null) {
      void webLogin.start(webLoginMessage);
    }
    // A template deeplink (imbue-studio://create?git_url= -> /create/template?
    // git_url=) that lands while a machine is displayed floats the stepper as a
    // modal over that machine (create new OR add to it), the SPA heir of the
    // legacy /create/template/modal; with no machine it passes through to the
    // full-page stepper. (Electron decided this via mru.currentWorkspaceId; here
    // the displayed machine is the same signal, captured before we navigate.)
    const gitUrl = parsed.searchParams.get("git_url");
    const displayed = shell.displayedWorkspaceAnyId;
    if (
      parsed.pathname === "/create/template" &&
      gitUrl &&
      displayed !== null
    ) {
      const query: Record<string, string> = {
        workspace: shell.stores.workspaces.toAgentScopedId(displayed),
        git_url: gitUrl,
      };
      const branch = parsed.searchParams.get("branch");
      if (branch) query.branch = branch;
      m.route.set(shell.hubRoute("/create/template"), query);
      return;
    }
    // A bare hub spelling from outside (Electron's home load, a deeplink's
    // /create) is this window's account's page.
    const target = isHubPage(parsed.pathname)
      ? shell.hubRoute(parsed.pathname)
      : parsed.pathname;
    shell.routeTo(target + parsed.search);
  } catch {
    shell.routeToHub();
  }
}

/** The ``?review=`` or ``?chat=`` param to carry into the workspace route,
 * when `urlString` is a workspace-display deep link that names one; empty
 * otherwise. Scoped to the display shape on purpose: the other URL shapes
 * parseWorkspaceIdFromUrl accepts (the platform's own addresses for a
 * workspace) are not SPA routes and such a param on them means nothing here. */
function deepLinkQueryOf(urlString: string): Record<string, string> {
  try {
    const base =
      typeof window !== "undefined"
        ? window.location.origin
        : "http://localhost";
    const parsed = new URL(urlString, base);
    if (workspaceDisplayIdFromPath(parsed.pathname) === null) return {};
    const query: Record<string, string> = {};
    for (const name of ["review", "chat"]) {
      const value = parsed.searchParams.get(name);
      if (value !== null && value !== "") query[name] = value;
    }
    return query;
  } catch {
    return {};
  }
}

/** The workspace a URL arriving from outside the router names: one of the
 * platform's own addresses for a workspace, or the app's workspace route. */
export function parseWorkspaceIdFromUrl(urlString: string): string | null {
  if (!urlString) return null;
  const addressed = getPlatform().workspace.addresses.workspaceIdOf(urlString);
  if (addressed !== null) return addressed;
  try {
    const base =
      typeof window !== "undefined"
        ? window.location.origin
        : "http://localhost";
    return workspaceDisplayIdFromPath(new URL(urlString, base).pathname);
  } catch {
    return null;
  }
}
