// @vitest-environment jsdom
//
// A workspace's pages in Settings on the web's adapter, assembled over a
// fake connector and a fake share gateway as the page the connector serves
// assembles it: each page is mounted, and its controls are worked as a
// person works them.

import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests, registerAppContext } from "../../app-context";
import { getAppQueryClient } from "../../models/queryClient";
import type { PlatformAdapter } from "../../platform/adapter";
import { operationEnd } from "../../platform/lifecycle/operation";
import {
  OWNER_EMAIL,
  OWNER_USER_ID,
  until,
} from "../../platform/web/fakeConnector.testing";
import { begun } from "../../platform/web/lifecycle/fakes.testing";
import { WebWorld } from "../../platform/web/world.testing";
import type { Browser } from "../../platform/web/world.testing";
import { resticEnvOf } from "../../platform/web/workspace/fakeShell.testing";
import {
  SETTLING_SWEEP_DELAY_MS,
  UPDATE_SWEEP_INTERVAL_MS,
} from "../../platform/workspace/updateTracker";
import { buttonLabelled, mountInBody } from "../../testing";
import { ShellState } from "../shell/shell-state";
import { SettingsPage } from "./SettingsPage";
import { OWN_STORAGE_ELSEWHERE_LINE } from "./workspace/BackupGroup";

// The adapter a page finds as the running app's. The singletons a module
// makes as it is imported take the real one, as they do in the app.
const running = vi.hoisted(() => ({
  platform: null as PlatformAdapter | null,
}));
vi.mock("../../platform/current", async (importOriginal) => {
  const original =
    await importOriginal<typeof import("../../platform/current")>();
  return { getPlatform: () => running.platform ?? original.getPlatform() };
});

const cleanups: (() => void)[] = [];

afterEach(() => {
  for (const cleanup of cleanups.splice(0)) cleanup();
  document.body.replaceChildren();
  getAppQueryClient().clear();
  clearAppContextForTests();
  vi.restoreAllMocks();
  running.platform = null;
});

interface OnTheWeb {
  world: WebWorld;
  browser: Browser;
  workspaceId: string;
  hostId: string;
  /** Settings mounted on one page of the workspace's. */
  open(group: string): HTMLElement;
}

/** A browser signed in to an account with one workspace it created, whose
 * row the feed has delivered. */
async function workspaceOnTheWeb(): Promise<OnTheWeb> {
  const world = new WebWorld();
  const browser = world.openBrowser();
  await browser.openAccount();
  const created = await operationEnd(
    begun(
      await browser.platform.lifecycle.creation.create({ host_name: "Alpha" }),
    ),
  );
  expect(created).toMatchObject({ ok: true, body: { outcome: "done" } });
  const machine = world.connector.machines[0];
  const workspaceId = machine.agent_id;

  running.platform = browser.platform;
  browser.startFeed();
  cleanups.push(() => browser.platform.feed.stop());
  await until(() =>
    browser.stores.workspaces.workspaces.some(
      (entry) => entry.id === workspaceId && entry.liveness === "RUNNING",
    ),
  );
  const shell = new ShellState(
    browser.stores,
    undefined,
    undefined,
    undefined,
    undefined,
    browser.platform,
  );
  shell.accountId = OWNER_USER_ID;
  registerAppContext({ stores: browser.stores, shell });
  vi.spyOn(m.route, "set").mockImplementation(() => undefined);

  return {
    world,
    browser,
    workspaceId,
    hostId: machine.host_id,
    open(group) {
      vi.spyOn(m.route, "get").mockReturnValue(
        `/settings?account=${OWNER_USER_ID}&workspace=${workspaceId}&tab=workspace&group=${group}`,
      );
      const root = mountInBody(() => m(SettingsPage));
      cleanups.push(() => m.mount(root, null));
      return root;
    },
  };
}

/** Wait until the page shows `selector`, drawing it again on the way. */
async function shown<E extends Element = HTMLElement>(
  root: ParentNode,
  selector: string,
): Promise<E> {
  await until(() => {
    m.redraw.sync();
    return root.querySelector(selector) !== null;
  });
  return root.querySelector(selector) as E;
}

function type(input: HTMLInputElement, value: string): void {
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
  m.redraw.sync();
}

function choose(select: HTMLSelectElement, value: string): void {
  select.value = value;
  select.dispatchEvent(new Event("change", { bubbles: true }));
  m.redraw.sync();
}

/** Wait until the encrypted part of the workspace's record is as `isSo`
 * says. */
async function recordSecretsUntil(
  world: WebWorld,
  browser: Browser,
  workspaceId: string,
  isSo: (secrets: Record<string, unknown>) => boolean,
): Promise<void> {
  let read: Record<string, unknown> | null = null;
  let revisionRead = -1;
  await until(() => {
    const revision = world.connector.records.get(workspaceId)?.[
      "revision"
    ] as number;
    if (revision !== revisionRead) {
      revisionRead = revision;
      read = null;
      void world.recordSecrets(browser, workspaceId).then((secrets) => {
        if (revisionRead === revision) read = secrets;
      });
    }
    return read !== null && isSo(read);
  });
}

function groupsListed(root: ParentNode): string[] {
  return [...root.querySelectorAll("[data-settings-group]")].map(
    (entry) => entry.getAttribute("data-settings-group") ?? "",
  );
}

describe("a workspace's settings on the web", () => {
  it("lists the pages the web can serve, and draws General from the workspace's record and the signed-in account", async () => {
    const { workspaceId, open } = await workspaceOnTheWeb();

    const root = open("general");
    const name = await shown<HTMLInputElement>(root, "#workspace-name-input");

    expect(groupsListed(root)).toEqual([
      "general",
      "permissions",
      "sharing",
      "backup",
      "updates",
      "suggestions",
    ]);
    expect(root.querySelector("#options-load-error")).toBeNull();
    expect(name.value).toBe("Alpha");
    expect(root.querySelectorAll("#color-swatches [role=radio]")).toHaveLength(
      10,
    );
    expect(root.textContent).toContain(workspaceId);
    expect(root.textContent).toContain(OWNER_EMAIL);
    // What only a computer of the user's knows is not offered.
    expect(root.querySelector("#ssh-section")).toBeNull();
  });

  it("renames and recolours the workspace in its record", async () => {
    const { world, workspaceId, open } = await workspaceOnTheWeb();
    const root = open("general");

    type(await shown<HTMLInputElement>(root, "#workspace-name-input"), "Beta");
    (await shown(root, "#rename-save-btn")).click();
    await until(
      () =>
        world.connector.records.get(workspaceId)?.["display_name"] === "Beta",
    );
    m.redraw.sync();
    expect(root.querySelector("#rename-error")).toBeNull();
    expect(root.querySelector("#rename-refusal")).toBeNull();

    const swatch = await shown(root, '[data-color="#9fbbd3"]');
    swatch.click();
    await until(
      () => world.connector.records.get(workspaceId)?.["color"] === "#9fbbd3",
    );
    m.redraw.sync();
    expect(root.querySelector("#color-error")).toBeNull();
  });

  it("saves a grant in the workspace, tells the connector, and invites the person granted", async () => {
    const { world, hostId, open } = await workspaceOnTheWeb();
    const root = open("sharing");

    await shown(root, "#ws-share-invite");
    // Web access is given and taken away from the desktop app.
    expect(root.querySelector("#ws-share-publish")).toBeNull();
    expect(root.querySelector("#ws-share-turn-on")).toBeNull();
    expect(root.querySelector("#ws-share-off-notice")).toBeNull();
    // The apps the workspace can share come with the read of its sharing.
    await shown(root, "#settings-sharing-targets");
    await until(() => {
      m.redraw.sync();
      return (root.textContent ?? "").includes("Web");
    });

    type(
      await shown<HTMLInputElement>(root, "#ws-share-add-value"),
      "carol@example.org",
    );
    (await shown(root, "#ws-share-add-btn")).click();

    const emailsOf = (grants: unknown): unknown =>
      (grants as { workspace?: { emails?: unknown } }).workspace?.emails;
    await until(
      () =>
        JSON.stringify(emailsOf(world.shell.grants)) ===
        '["carol@example.org"]',
    );
    // The connector is told what the workspace now holds.
    await until(
      () =>
        JSON.stringify(emailsOf(world.connector.pushedGrants.get(hostId))) ===
        '["carol@example.org"]',
    );
    await until(() => world.connector.invitations.length === 1);
    expect(world.connector.invitations[0]).toMatchObject({
      hostId,
      invitation: { email: "carol@example.org", workspace_name: "Alpha" },
    });
    m.redraw.sync();
    expect(root.querySelector("#ws-share-refusal")).toBeNull();
  });

  it("refuses a grant to a whole public mail provider on the page, before anything is sent", async () => {
    const { world, open } = await workspaceOnTheWeb();
    const root = open("sharing");

    choose(
      await shown<HTMLSelectElement>(root, "#ws-share-add-kind"),
      "email_domain",
    );
    type(
      await shown<HTMLInputElement>(root, "#ws-share-add-value"),
      "gmail.com",
    );
    (await shown(root, "#ws-share-add-btn")).click();

    await shown(root, "#ws-share-refusal");
    expect(world.shell.lines).not.toContain(
      "PUT /api/workspace/sharing/grants",
    );
    expect(world.shell.grants).toMatchObject({
      workspace: { email_domains: [] },
    });
  });

  it("refuses a name another workspace of the account has, in any case of letters, and leaves the record as it was", async () => {
    const { world, workspaceId, open } = await workspaceOnTheWeb();
    const other = world.connector.addMachine("beta");
    world.connector.writeRecord(other.agent_id, {
      display_name: "Beta",
      device_label: "web",
    });
    const root = open("general");

    type(await shown<HTMLInputElement>(root, "#workspace-name-input"), "BETA");
    (await shown(root, "#rename-save-btn")).click();

    const refusal = await shown(root, "#rename-error, #rename-refusal");
    expect(refusal.textContent).toContain(
      "There's already a workspace called BETA",
    );
    expect(world.connector.records.get(workspaceId)?.["display_name"]).toBe(
      "Alpha",
    );
  });

  it("turns the workspace's backups off and on again, to Imbue Studio's storage, and its record follows", async () => {
    const { world, browser, workspaceId, open } = await workspaceOnTheWeb();
    const envText = resticEnvOf(
      "rest:https://backups.example.com/u/alpha/",
      "token-1",
    );
    world.shell.destination = "IMBUE_CLOUD";
    world.shell.resticEnv = envText;
    browser.platform.workspace.readings.refresh(workspaceId);
    const root = open("backup");

    // The page says where the backups go, from the workspace's own account.
    await until(() => {
      m.redraw.sync();
      return (
        root.querySelector("#backup-destination")?.textContent ===
        "This workspace's backups are kept in Imbue Studio's storage."
      );
    });
    (await shown(root, "#backup-configure-toggle-btn")).click();
    const select = await shown<HTMLSelectElement>(
      root,
      "#backup-provider-select",
    );
    // Where backups go is not chosen on the web.
    expect([...select.options].map((option) => option.value)).toEqual([
      "IMBUE_CLOUD",
      "NONE",
    ]);

    choose(select, "NONE");
    buttonLabelled(root, "Save").click();
    await until(() => world.shell.resticEnv === null);
    // The record keeps the credentials it held, out of use.
    await recordSecretsUntil(
      world,
      browser,
      workspaceId,
      (secrets) =>
        secrets["restic_env"] === undefined &&
        JSON.stringify(secrets["restic_env_archived"]) ===
          JSON.stringify({
            "rest:https://backups.example.com/u/alpha": envText,
          }),
    );

    choose(
      await shown<HTMLSelectElement>(root, "#backup-provider-select"),
      "IMBUE_CLOUD",
    );
    await until(() => {
      m.redraw.sync();
      return !buttonLabelled(root, "Save").disabled;
    });
    buttonLabelled(root, "Save").click();
    await until(() => world.shell.resticEnv === envText);
    await recordSecretsUntil(
      world,
      browser,
      workspaceId,
      (secrets) => secrets["restic_env"] === envText,
    );
    // The workspace kept its credentials, so the connector was asked for none.
    expect(world.connector.repositories).toEqual([]);
  });

  it("says a workspace that backs up to storage of the user's own is managed from the desktop app, and offers no way to move it", async () => {
    const { world, browser, workspaceId, open } = await workspaceOnTheWeb();
    // A desktop moved the workspace's backups to storage of the user's own.
    world.shell.destination = "OWN_STORAGE";
    world.shell.resticEnv =
      "RESTIC_REPOSITORY=s3:https://storage.example/bucket\nAWS_ACCESS_KEY_ID=key\nRESTIC_PASSWORD=made-in-the-workspace\n";
    browser.platform.workspace.readings.refresh(workspaceId);
    const root = open("backup");

    const line = await shown(root, "#backup-managed-elsewhere");

    expect(line.textContent).toBe(OWN_STORAGE_ELSEWHERE_LINE);
    expect(root.querySelector("#backup-configure-toggle-btn")).toBeNull();
    // The adapter refuses the move too, for a page that asked anyway.
    const refused = await browser.platform.workspace.backupService.configure(
      workspaceId,
      {
        backup_provider: "IMBUE_CLOUD",
        api_key_env: "",
      },
    );
    expect(refused).toMatchObject({
      ok: false,
      body: { code: "MANAGED_FROM_DESKTOP" },
    });
    expect(world.shell.destination).toBe("OWN_STORAGE");
  });

  it("says on the Backup page that the workspace's backups are not running while it awaits storage the plan has no room for", async () => {
    const { world, browser, workspaceId, open } = await workspaceOnTheWeb();
    world.connector.repositoryLimit = 0;
    world.shell.destination = "IMBUE_CLOUD";
    browser.platform.workspace.readings.refresh(workspaceId);
    const root = open("backup");

    const problem = await shown(root, "#backup-setup-problem");

    expect(problem.textContent).toContain("no room");
  });

  it("reads and changes the workspace's suggestion switches through the workspace's own routes", async () => {
    const { world, open } = await workspaceOnTheWeb();
    world.shell.suggestions = {
      is_next_step_suggestions_enabled: true,
      is_new_chat_suggestions_enabled: false,
    };
    const root = open("suggestions");

    await until(() => {
      m.redraw.sync();
      return (
        root
          .querySelector("#ws-suggestions-group")
          ?.getAttribute("data-status") === "ready"
      );
    });
    expect(root.querySelector("#suggestions-unavailable")).toBeNull();
    const switches = [
      ...root.querySelectorAll<HTMLElement>("[data-suggestion-switch]"),
    ];
    expect(switches).toHaveLength(2);

    (switches[0].querySelector("button, input") ?? switches[0]).dispatchEvent(
      new MouseEvent("click", { bubbles: true }),
    );

    await until(
      () => world.shell.suggestions.is_next_step_suggestions_enabled === false,
    );
    expect(world.shell.suggestions.is_new_chat_suggestions_enabled).toBe(false);
    expect(world.shell.lines).toContain("PUT /api/workspace/suggestions");
  });

  it("gives the workspace an auto-update setting of its own, written into the workspace", async () => {
    const { world, open } = await workspaceOnTheWeb();
    const root = open("updates");

    await shown(root, "#ws-updates-group");
    const manual = await shown<HTMLInputElement>(
      root,
      '[data-auto-update-choice="manual"] input',
    );
    // The account's own setting is changed in the app's settings, which the
    // web does not have a page for.
    expect(root.querySelector("#ws-auto-update-change")).toBeNull();

    manual.click();

    await until(
      () =>
        world.shell.updateSettings?.["is_auto_update_enabled_here"] === false,
    );
    m.redraw.sync();
    expect(root.querySelector("#ws-auto-update-error")).toBeNull();
  });

  it("moves the workspace to another release channel, which the next open of it leaves alone, and names that channel's version once the workspace has read it", async () => {
    const { world, browser, workspaceId, open } = await workspaceOnTheWeb();
    // The stand-in workspace holds no update settings until the tab that
    // finds it without gives it some, and is read again, on the tracker's
    // next tick, once it has had its minute to read its channel's version.
    await until(() => world.shell.updateSettings !== null);
    await world.clock.advance(2 * SETTLING_SWEEP_DELAY_MS);
    const root = open("updates");
    const select = await shown<HTMLSelectElement>(root, "#ws-release-channel");
    await until(() => {
      m.redraw.sync();
      return select.value === "stable";
    });
    expect(
      [...select.options].map((option) => [option.value, option.text]),
    ).toEqual([
      ["stable", "Stable"],
      ["beta", "Beta"],
      ["alpha", "Alpha"],
    ]);

    choose(select, "beta");

    await until(() => world.shell.updateSettings?.["channel"] === "beta");
    // The browser itself still creates on stable, and writes the account's
    // settings into the workspace whenever it opens it.
    expect(browser.channel).toBe("stable");
    const opened = await browser.platform.workspace.heldSettings.write(workspaceId);
    expect(opened.updateSettings.outcome).toBe("UNCHANGED");
    expect(world.shell.updateSettings?.["channel"]).toBe("beta");
    await until(() => {
      m.redraw.sync();
      return (
        root.querySelector<HTMLSelectElement>("#ws-release-channel")?.value ===
        "beta"
      );
    });
    expect(root.querySelector("#ws-release-channel-error")).toBeNull();

    // The version the workspace kept is the channel's it left: its row names
    // none until its dispatcher has read the new channel's.
    const supportedVersion = () =>
      browser.platform.workspace.updates.rows.current().updates?.[workspaceId]
        ?.supported_version;
    await until(() => supportedVersion() === "");
    world.shell.readChannelVersion("minds-v0.5.0");
    await world.clock.advance(UPDATE_SWEEP_INTERVAL_MS);
    await until(() => supportedVersion() === "minds-v0.5.0");
  });
});

describe("the web's own settings", () => {
  it("offers the channel a new workspace is created on, keeps the choice in the browser, and claims the next workspace on it", async () => {
    const { world, browser, workspaceId } = await workspaceOnTheWeb();
    // The stand-in workspace holds no update settings until the tab that
    // finds it without gives it some, with the channel the browser is on
    // then.
    await until(() => world.shell.updateSettings !== null);
    vi.spyOn(m.route, "get").mockReturnValue(
      `/settings?account=${OWNER_USER_ID}&tab=accounts`,
    );
    const root = mountInBody(() => m(SettingsPage));
    cleanups.push(() => m.mount(root, null));
    const select = await shown<HTMLSelectElement>(root, "#new-workspace-channel");
    expect(select.value).toBe("stable");

    choose(select, "alpha");

    expect(browser.channel).toBe("alpha");
    expect(
      root.querySelector<HTMLSelectElement>("#new-workspace-channel")?.value,
    ).toBe("alpha");
    // The workspace that is there already stays on the channel it holds,
    // also when the browser next writes the account's settings into it.
    const opened = await browser.platform.workspace.heldSettings.write(workspaceId);
    expect(opened.updateSettings.outcome).toBe("UNCHANGED");
    expect(world.shell.updateSettings?.["channel"]).toBe("stable");

    const created = await operationEnd(
      begun(
        await browser.platform.lifecycle.creation.create({ host_name: "Beta" }),
      ),
    );

    expect(created).toMatchObject({ ok: true, body: { outcome: "done" } });
    const claims = world.connector.sent.filter(
      (request) => request.path === "/hosts/claim",
    );
    expect(claims.map((claim) => (claim.body as { channel?: unknown }).channel)).toEqual([
      "stable",
      "alpha",
    ]);
  });
});
