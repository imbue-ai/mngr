// Test helpers for the landing page's suites: the closure component
// bootstrapped as the router would, and the extras answer that says
// discovery settled with nothing locked.

import m from "mithril";
import { expect, vi } from "vitest";
import type { UiWorkspaceEntry } from "../../platform/feed/messages";
import type { AnyVnode } from "../../testing";
import {
  accountEntry,
  accountsMessage,
  allText,
  attrsOf,
  byId,
  collectVnodes,
  jsonResponse,
  recordingFetch,
  required,
  updatesShell,
  withAttr,
  workspacesMessage,
} from "../../testing";
import { CardMenu, type CardMenuItem } from "../components/CardMenu";
import { HomeAppIcon } from "../components/HomeAppIcon";
import { TabStrip } from "../components/TabStrip";
import { LandingPage } from "./LandingPage";

type FetchImpl = (url: string, init?: RequestInit) => Promise<Response>;

/** The one account signed in on the hubs these suites draw. */
export const ALICE = accountEntry({ user_id: "user-alice", email: "alice@example.com" });

/** Alice's account as her create form's defaults name it. */
export const ALICES_FORM_ACCOUNT = {
  user_id: ALICE.user_id,
  email: ALICE.email,
  state: "SIGNED_IN" as const,
  is_connection_owner_eligible: true,
};

/** The landing extras every page init fetches: discovery done, nothing locked. */
export const SETTLED_LANDING_EXTRAS = {
  is_discovery_complete: true,
  has_restorable_workspaces: false,
  destroying_status_by_agent_id: {},
  orphaned_failed_destroys: [],
  locked_account_emails: [],
  master_password_removed_account_emails: [],
};

/** The page constructed and initialized as the router would, `fetchImpl` answering its fetches. */
export function initLandingPage(fetchImpl: FetchImpl) {
  vi.stubGlobal("fetch", fetchImpl);
  const routeSet = vi.spyOn(m.route, "set").mockImplementation(() => undefined);
  const redraw = vi.spyOn(m, "redraw").mockImplementation(() => undefined);
  const vnode = m(LandingPage, {}) as m.Vnode;
  const page = (LandingPage as unknown as (v: m.Vnode) => m.Component)(vnode);
  page.oninit?.call(page, vnode as m.VnodeDOM);
  const view = () =>
    (page.view as unknown as (v: m.Vnode) => m.Vnode).call(page, vnode);
  return { page, vnode, routeSet, redraw, view };
}

/**
 * The page in a window on Alice's hub, Alice the one account signed in:
 * `workspaces` are the account's rows (the fixture's one row when omitted)
 * and `fetchImpl` answers the page's fetches (the settled extras by default).
 */
export function initPageOnAlicesHub(
  options: {
    workspaces?: readonly UiWorkspaceEntry[];
    fetchImpl?: FetchImpl;
    /** False for a page whose list of workspaces nothing has answered yet. */
    isListRead?: boolean;
  } = {},
) {
  const shell = updatesShell({}, false);
  shell.stores.accounts.applyAccountsMessage(accountsMessage([ALICE], ALICE.user_id));
  shell.accountId = ALICE.user_id;
  const message = workspacesMessage();
  if (options.isListRead ?? true)
    shell.stores.workspaces.applyWorkspacesMessage({
      ...message,
      workspaces: [...(options.workspaces ?? message.workspaces)],
    });
  const fetchImpl =
    options.fetchImpl ?? recordingFetch(() => Promise.resolve(jsonResponse(SETTLED_LANDING_EXTRAS))).fetchImpl;
  return { shell, ...initLandingPage(fetchImpl) };
}

/** Have the router answer the page as opened at `route` (a path and its query), as `m.route.get` and
 * `m.route.param` would once it resolved there. */
export function routeAt(route: string): void {
  const params = new URLSearchParams(route.split("?")[1] ?? "");
  vi.spyOn(m.route, "get").mockReturnValue(route);
  vi.spyOn(m.route, "param").mockImplementation(((key?: string) =>
    key === undefined ? undefined : (params.get(key) ?? undefined)) as typeof m.route.param);
}

/** The page's tab strip in the rendered tree. */
export function stripOf(rendered: unknown): AnyVnode {
  return required(collectVnodes(rendered).find((v) => v.tag === TabStrip));
}

/** Switch the page to `tab` through the strip, as a click would. */
export function selectTab(rendered: unknown, tab: string): void {
  (attrsOf(stripOf(rendered)).onSelect as (id: string) => void)(tab);
}

/** The strip's tabs as their ids and counts. */
export function tabsOf(rendered: unknown): { id: string; count?: number }[] {
  return (attrsOf(stripOf(rendered)).tabs as { id: string; count?: number }[]).map(({ id, count }) => ({ id, count }));
}

/** The app icons (own and shared) in the rendered tree, in page order. */
export function appIcons(rendered: unknown): AnyVnode[] {
  return collectVnodes(rendered).filter((v) => v.tag === HomeAppIcon);
}

/** The items of every card menu in the tree, flattened. */
export function menuItems(node: unknown): CardMenuItem[] {
  return collectVnodes(node)
    .filter((v) => v.tag === CardMenu)
    .flatMap((v) => attrsOf(v).items as CardMenuItem[]);
}

/** The one card-menu item in the tree labelled `label`. */
export function menuItem(node: unknown, label: string): CardMenuItem {
  return required(menuItems(node).find((item) => item.label === label));
}

/** Which tab's panel the page rendered. */
export function panelOf(rendered: unknown): string {
  return String(attrsOf(required(withAttr(rendered, "data-home-tab-panel")[0]))["data-home-tab-panel"]);
}

/** The page's footer of community links, as each link's text and where it goes: required, and the last thing the page
 * draws. */
export function communityFooterOf(rendered: unknown): { text: string; href: unknown; target: unknown; rel: unknown }[] {
  const root = rendered as AnyVnode;
  const children = (root.children as AnyVnode[]).filter((child) => child !== null);
  expect(attrsOf(children[children.length - 1]).id, "the footer is not the page's last part").toBe("home-community");
  const footer = required(byId(rendered, "home-community"));
  expect(allText(footer)).toMatch(/^Join our:/);
  return collectVnodes(footer)
    .filter((vnode) => vnode.tag === "a")
    .map((link) => ({ text: allText(link), href: attrsOf(link).href, target: attrsOf(link).target, rel: attrsOf(link).rel }));
}
