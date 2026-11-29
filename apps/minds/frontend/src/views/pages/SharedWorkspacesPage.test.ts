import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests, registerAppContext } from "../../app-context";
import type { UiAccountEntry } from "../../platform/feed/messages";
import { createEmptyStores } from "../../models/boot";
import type { SharedWorkspaceRow } from "../../models/sharedWorkspaces";
import { AccountSharesServers } from "../../platform/connector/shares.testing";
import * as current from "../../platform/current";
import { getPlatform } from "../../platform/current";
import type { AnyVnode } from "../../testing";
import {
  accountEntry,
  accountsMessage,
  allText,
  collectVnodes,
  forwardedResponse,
  jsonResponse,
  renderDeep,
  secondAccountEntry,
  settle,
  sharedWorkspaceRow,
  withAttr,
  withCapabilities,
} from "../../testing";
import { ShellState } from "../shell/shell-state";
import { SharedWorkspacesPage } from "./SharedWorkspacesPage";

const ALICE = accountEntry();

const BOB = secondAccountEntry();

afterEach(() => {
  clearAppContextForTests();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function row(account: UiAccountEntry, overrides: Partial<SharedWorkspaceRow> = {}): SharedWorkspaceRow {
  return sharedWorkspaceRow({ account_email: account.email, ...overrides });
}

/** The connector and the backend behind the page: they hold what makes each account's rows, and an account they
 * hold nothing for is one Imbue Cloud fails to read. */
function stubSharesFetch(rowsByAccount: ReadonlyMap<UiAccountEntry, SharedWorkspaceRow[]>): AccountSharesServers {
  const servers = new AccountSharesServers();
  for (const [account, rows] of rowsByAccount) servers.set(account.user_id, { email: account.email, rows });
  vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
    Promise.resolve(servers.answer(String(input), init) ?? jsonResponse({ error: "no such account" }, 404)),
  );
  return servers;
}

function mountPage(accounts: UiAccountEntry[]): {
  component: m.Component;
  vnode: m.Vnode;
  stores: ReturnType<typeof createEmptyStores>;
  render: () => AnyVnode;
  renderShallow: () => AnyVnode;
} {
  vi.spyOn(m, "redraw").mockImplementation(() => undefined);
  const stores = createEmptyStores();
  stores.accounts.applyAccountsMessage(accountsMessage(accounts));
  registerAppContext({ stores, shell: new ShellState(stores) });
  const component = SharedWorkspacesPage as unknown as m.Component;
  const vnode = m(component as m.ComponentTypes) as m.Vnode;
  // What mithril's initComponent does before the first hook: the page keeps
  // its model on vnode.state.
  (vnode as { state: unknown }).state = Object.create(component) as unknown;
  component.oninit?.call(vnode.state, vnode);
  return {
    component,
    vnode,
    stores,
    render: () => renderDeep((component.view as (v: m.Vnode) => AnyVnode).call(vnode.state, vnode)) as AnyVnode,
    renderShallow: () => (component.view as (v: m.Vnode) => AnyVnode).call(vnode.state, vnode),
  };
}

describe("SharedWorkspacesPage", () => {
  it("renders one account's rows, flagging the leaked one", async () => {
    const leaked = row(ALICE, {
      host_id: "host-" + "b".repeat(32),
      workspace_id: "agent-beta",
      display_name: "beta",
      record_state: "destroyed",
      is_likely_leaked: true,
    });
    stubSharesFetch(new Map([[ALICE, [row(ALICE), leaked]]]));
    const { render } = mountPage([ALICE]);
    await settle();

    const root = render();

    const text = allText(root);
    expect(text).toContain("alpha");
    expect(text).toContain("beta");
    expect(text).toContain("1 share looks leaked");
    expect(withAttr(root, "data-leaked").map((node) => node.attrs?.["data-leaked"])).toEqual([leaked.host_id]);
    // A single account gets no per-account heading.
    expect(collectVnodes(root).filter((node) => node.tag === "h2")).toEqual([]);
  });

  it("offers to remove the share of a workspace still in use only where it could be given an address again", async () => {
    const inUse = row(ALICE, { is_hosted_here: false });
    const gone = row(ALICE, {
      host_id: "host-" + "c".repeat(32),
      workspace_id: "agent-gamma",
      display_name: "gamma",
      record_state: "destroyed",
      is_hosted_here: false,
    });
    stubSharesFetch(new Map([[ALICE, [inUse, gone]]]));
    const removeButtons = (root: AnyVnode): number =>
      collectVnodes(root).filter((node) => node.tag === "button" && allText(node) === "Remove").length;

    const publishing = mountPage([ALICE]);
    await settle();
    expect(removeButtons(publishing.render())).toBe(2);

    const real = getPlatform();
    vi.spyOn(current, "getPlatform").mockReturnValue(withCapabilities(real, { hasPublishing: false }));
    const withoutPublishing = mountPage([ALICE]);
    await settle();
    // Only the share of the workspace that is gone: removing the other's would cut the web off from it.
    expect(removeButtons(withoutPublishing.render())).toBe(1);
  });

  it("picks up an account that signs in after it opened", async () => {
    stubSharesFetch(new Map([[ALICE, [row(ALICE)]]]));
    const { component, vnode, stores, render } = mountPage([]);
    await settle();
    expect(allText(render())).toContain("Sign in to an account");

    stores.accounts.applyAccountsMessage(accountsMessage([ALICE]));
    component.onupdate?.call(vnode.state, vnode as m.VnodeDOM);
    await settle();

    expect(allText(render())).toContain("alpha");
  });

  it("says why an account's shares could not be read, with a Try again that reads them again", async () => {
    let isFailing = true;
    const servers = stubSharesFetch(new Map([[ALICE, [row(ALICE)]]]));
    servers.intercept = (line) =>
      isFailing && line === "GET /shares" ? forwardedResponse({ detail: "boom" }, 503) : null;
    const { render, renderShallow } = mountPage([ALICE]);
    await settle();

    const notice = collectVnodes(renderShallow()).find(
      (node) =>
        node.attrs?.id === `shared-workspaces-load-error-${ALICE.user_id}` && node.attrs.error !== undefined,
    );
    if (notice === undefined) throw new Error("the failure was not drawn");
    const attrs = notice.attrs as {
      error: { message: string; details: string };
      actions: { label: string; onclick: () => void }[];
      isBugReportOffered: boolean;
    };
    expect(attrs.error.message).toBe(
      "Couldn't read this account's shared workspaces from Imbue Cloud. Try again. If this persists, report a bug.",
    );
    expect(attrs.error.details).toContain("boom");
    expect(attrs.isBugReportOffered).toBe(true);
    expect(attrs.actions.map((action) => action.label)).toEqual(["Try again"]);

    isFailing = false;
    attrs.actions[0].onclick();
    await settle();

    expect(allText(render())).toContain("alpha");
  });

  it("renders a heading per account when several are signed in", async () => {
    stubSharesFetch(
      new Map([
        [ALICE, [row(ALICE)]],
        [
          BOB,
          [
            row(BOB, {
              host_id: "host-" + "c".repeat(32),
              display_name: "gamma",
              device_label: "desk",
              is_hosted_here: false,
            }),
          ],
        ],
      ]),
    );
    const { render } = mountPage([ALICE, BOB]);
    await settle();

    const root = render();

    const headings = collectVnodes(root)
      .filter((node) => node.tag === "h2")
      .map((node) => allText(node));
    expect(headings).toEqual([ALICE.email, BOB.email]);
    expect(allText(root)).toContain("gamma");
  });
});
