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
import { OWN_STORAGE_NEEDS_MASTER_PASSWORD_SENTENCE } from "../../models/masterPassword";
import { operationEnd } from "../../platform/lifecycle/operation";
import {
  OWNER_EMAIL,
  OWNER_USER_ID,
  until,
} from "../../platform/web/fakeConnector.testing";
import { begun } from "../../platform/web/lifecycle/fakes.testing";
import { WebWorld } from "../../platform/web/world.testing";
import type { Browser } from "../../platform/web/world.testing";
import { BACKUPS_LISTED_AFTER_UPDATE_SENTENCE } from "../../platform/web/workspace/backupBrowser";
import {
  ownStorageEnvOf,
  resticEnvOf,
} from "../../platform/web/workspace/fakeShell.testing";
import type { BackupSnapshotEntry } from "../../platform/workspace/backups";
import {
  SETTLING_SWEEP_DELAY_MS,
  UPDATE_SWEEP_INTERVAL_MS,
} from "../../platform/workspace/updateTracker";
import { buttonLabelled, buttonLabels, mountInBody } from "../../testing";
import { setPhoneLayoutForTests } from "../shell/phone";
import { ShellState } from "../shell/shell-state";
import { SettingsPage } from "./SettingsPage";
import { WORKSPACE_NOT_ANSWERING_LINE } from "./workspace/BackupGroup";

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

const ACCOUNT_TAB = "&tab=account";

/** Settings mounted in the signed-in account's window, on the address `query` adds to. */
function mountSettings(query: string): HTMLElement {
  vi.spyOn(m.route, "get").mockReturnValue(`/settings?account=${OWNER_USER_ID}${query}`);
  const root = mountInBody(() => m(SettingsPage));
  cleanups.push(() => m.mount(root, null));
  return root;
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
      return mountSettings(`&workspace=${workspaceId}&tab=workspace&group=${group}`);
    },
  };
}

const NEWER_BACKUP: BackupSnapshotEntry = {
  snapshot_id: "snap-new",
  time: "2026-11-28T10:00:00Z",
  tags: [],
  total_size_bytes: 2048,
};
const OLDER_BACKUP: BackupSnapshotEntry = {
  snapshot_id: "snap-old",
  time: "2026-11-28T09:00:00Z",
  tags: [],
  total_size_bytes: 1024,
};

/** `workspaceOnTheWeb`, with the workspace backing up to Imbue Studio's
 * storage and `snapshots` in its repository. */
async function backedUpWorkspaceOnTheWeb(
  snapshots: BackupSnapshotEntry[] = [],
): Promise<OnTheWeb> {
  const onTheWeb = await workspaceOnTheWeb();
  const { shell } = onTheWeb.world;
  shell.destination = "IMBUE_CLOUD";
  shell.resticEnv = resticEnvOf(
    "rest:https://backups.example.com/u/alpha/",
    "token-1",
  );
  shell.snapshots = snapshots;
  return onTheWeb;
}

/** `backedUpWorkspaceOnTheWeb`, on a template from before workspaces listed
 * their backups. */
async function workspaceFromBeforeBackupLists(): Promise<OnTheWeb> {
  const onTheWeb = await backedUpWorkspaceOnTheWeb();
  const { world, browser, workspaceId } = onTheWeb;
  world.shell.operations = world.shell.operations.filter(
    (operation) =>
      ![
        "backups.run.start",
        "backups.settings.write",
        "backups.snapshots.read",
        "backups.export.start",
        "backups.export.read",
      ].includes(operation),
  );
  browser.platform.workspace.routes.forgetStatus(workspaceId);
  return onTheWeb;
}

/** The workspace's Backup page, opened on a new read of the workspace. */
function openBackupPage({ browser, workspaceId, open }: OnTheWeb): HTMLElement {
  browser.platform.workspace.readings.refresh(workspaceId);
  return open("backup");
}

/** How many buttons labelled `label` the page draws, drawn again first. */
function buttonsDrawn(root: ParentNode, label: string): number {
  m.redraw.sync();
  return buttonLabels(root).filter((drawn) => drawn === label).length;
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
    expect([...select.options].map((option) => option.value)).toEqual([
      "IMBUE_CLOUD",
      "API_KEY",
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

  it("offers storage of the user's own only once the account has a master password, and says where one is set", async () => {
    const root = openBackupPage(await backedUpWorkspaceOnTheWeb());

    (await shown(root, "#backup-configure-toggle-btn")).click();
    const line = await shown(root, "#backup-own-storage-needs-master-password");

    expect(line.textContent).toContain(
      OWN_STORAGE_NEEDS_MASTER_PASSWORD_SENTENCE,
    );
    const option = root.querySelector<HTMLOptionElement>(
      '#backup-provider-select option[value="API_KEY"]',
    );
    expect(option?.disabled).toBe(true);
    // The link opens the Account tab, whose card is where a master password is set.
    (await shown(root, "#backup-own-storage-master-password-link")).click();
    const [route] = vi.mocked(m.route.set).mock.calls[0];
    const place = new URLSearchParams(String(route).split("?")[1]);
    expect(place.get("tab")).toBe("account");
    expect(place.has("settings_account")).toBe(false);
  });

  it("sends an account with a master password's backups to storage of its own, and keeps that storage's keys in the workspace's record", async () => {
    const onTheWeb = await backedUpWorkspaceOnTheWeb();
    const { world, browser, workspaceId } = onTheWeb;
    await browser.setMasterPassword();
    const root = openBackupPage(onTheWeb);

    (await shown(root, "#backup-configure-toggle-btn")).click();
    const select = await shown<HTMLSelectElement>(
      root,
      "#backup-provider-select",
    );
    await until(() => {
      m.redraw.sync();
      return (
        root.querySelector<HTMLOptionElement>(
          '#backup-provider-select option[value="API_KEY"]',
        )?.disabled === false
      );
    });
    expect(
      root.querySelector("#backup-own-storage-needs-master-password"),
    ).toBeNull();
    choose(select, "API_KEY");
    const typed = await shown<HTMLTextAreaElement>(
      root,
      "#backup-api-key-env-input",
    );
    typed.value =
      "RESTIC_REPOSITORY=s3:https://storage.example/bucket\nAWS_ACCESS_KEY_ID=key\n";
    typed.dispatchEvent(new Event("input", { bubbles: true }));
    buttonLabelled(root, "Save").click();

    const ownEnv = ownStorageEnvOf("s3:https://storage.example/bucket", {
      AWS_ACCESS_KEY_ID: "key",
    });
    await until(() => world.shell.resticEnv === ownEnv);
    expect(world.shell.destination).toBe("OWN_STORAGE");
    // What was typed went to the workspace alone.
    expect(JSON.stringify(world.connector.lines())).not.toContain(
      "storage.example",
    );
    await recordSecretsUntil(
      world,
      browser,
      workspaceId,
      (secrets) => secrets["restic_env"] === ownEnv,
    );
    // The master password now protects those keys, so it cannot be removed.
    const status =
      await browser.platform.account.masterPassword.read(OWNER_USER_ID);
    expect(status).toMatchObject({
      ok: true,
      value: {
        state: "SET",
        removalBlockers: [{ kind: "WORKSPACE", id: workspaceId }],
      },
    });
    expect(
      await browser.platform.account.masterPassword.remove(OWNER_USER_ID),
    ).toMatchObject({ ok: false, refusal: { kind: "REMOVAL_BLOCKED" } });
  });

  it("opens the storage form of a workspace on storage of the user's own on that choice, so that saving it as it opened moves nothing", async () => {
    const { world, browser, workspaceId, open } = await workspaceOnTheWeb();
    await browser.setMasterPassword();
    world.shell.destination = "OWN_STORAGE";
    world.shell.resticEnv = ownStorageEnvOf(
      "s3:https://storage.example/bucket",
      { AWS_ACCESS_KEY_ID: "key" },
    );
    browser.platform.workspace.readings.refresh(workspaceId);
    const root = open("backup");
    await until(() => {
      m.redraw.sync();
      return root.querySelector("#backup-destination") !== null;
    });

    (await shown(root, "#backup-configure-toggle-btn")).click();
    const select = await shown<HTMLSelectElement>(
      root,
      "#backup-provider-select",
    );

    expect(select.value).toBe("API_KEY");
    expect(world.shell.destination).toBe("OWN_STORAGE");
  });

  it("holds the save of a storage form that opened on storage of the user's own while that needs a master password, until another destination is picked", async () => {
    const { world, browser, workspaceId, open } = await workspaceOnTheWeb();
    world.shell.destination = "OWN_STORAGE";
    world.shell.resticEnv = ownStorageEnvOf(
      "s3:https://storage.example/bucket",
      {},
    );
    browser.platform.workspace.readings.refresh(workspaceId);
    const root = open("backup");
    const save = (): HTMLButtonElement =>
      root.querySelector<HTMLButtonElement>("#backup-configure-submit-btn")!;

    (await shown(root, "#backup-configure-toggle-btn")).click();
    await shown(root, "#backup-own-storage-needs-master-password");
    const select = await shown<HTMLSelectElement>(
      root,
      "#backup-provider-select",
    );
    await until(() => {
      m.redraw.sync();
      return select.value === "API_KEY";
    });

    expect(save().disabled).toBe(true);

    choose(select, "IMBUE_CLOUD");

    expect(save().disabled).toBe(false);
  });

  it("puts a storage form opened before the workspace said where its backups go on storage of the user's own once it has, and keeps a choice made since", async () => {
    const { world, browser, workspaceId, open } = await workspaceOnTheWeb();
    await browser.setMasterPassword();
    const root = open("backup");
    (await shown(root, "#backup-configure-toggle-btn")).click();
    const select = await shown<HTMLSelectElement>(
      root,
      "#backup-provider-select",
    );
    expect(select.value).toBe("IMBUE_CLOUD");

    world.shell.destination = "OWN_STORAGE";
    world.shell.resticEnv = ownStorageEnvOf(
      "s3:https://storage.example/bucket",
      { AWS_ACCESS_KEY_ID: "key" },
    );
    browser.platform.workspace.readings.refresh(workspaceId);
    await until(() => {
      m.redraw.sync();
      return select.value === "API_KEY";
    });
    expect(root.querySelector("#backup-api-key-env-input")).not.toBeNull();

    choose(select, "NONE");
    world.shell.resticEnv = ownStorageEnvOf(
      "s3:https://storage.example/another",
      {},
    );
    browser.platform.workspace.readings.refresh(workspaceId);
    await until(
      () =>
        browser.platform.workspace.readings.backupsOf(workspaceId)?.state
          .repository === "s3:https://storage.example/another",
    );
    m.redraw.sync();

    expect(select.value).toBe("NONE");
  });

  it("lists the workspace's backups with a download and no restore, and says how its runs stand", async () => {
    const root = openBackupPage(
      await backedUpWorkspaceOnTheWeb([NEWER_BACKUP, OLDER_BACKUP]),
    );

    await until(() => {
      m.redraw.sync();
      return root.textContent?.includes("Recent backups") === true;
    });
    await until(() => buttonsDrawn(root, "Download") === 2);

    expect(root.textContent).toContain("Last backup:");
    expect(buttonLabels(root)).not.toContain("Restore");
    expect(root.querySelector("#backup-restore-elsewhere")?.textContent).toBe(
      "To restore a backup, use the Imbue Studio desktop app.",
    );
    // The check of the backup service is this computer's, which the web is not.
    expect(root.textContent).not.toContain("Backup service verification");
    expect(root.textContent).not.toContain("Fix backup problems");
  });

  it("lists the workspace's backups again once the workspace says another has succeeded", async () => {
    const onTheWeb = await backedUpWorkspaceOnTheWeb([OLDER_BACKUP]);
    const { world, browser, workspaceId } = onTheWeb;
    const root = openBackupPage(onTheWeb);
    await until(() => buttonsDrawn(root, "Download") === 1);

    world.shell.snapshots = [NEWER_BACKUP, OLDER_BACKUP];
    world.shell.runs = {
      ...world.shell.runs,
      last_success_at: (world.shell.runs.last_success_at ?? 0) + 3600,
    };
    browser.platform.workspace.readings.refresh(workspaceId);

    await until(() => buttonsDrawn(root, "Download") === 2);
  });

  it("downloads a backup in a frame at the workspace's own address, once the workspace has reserved it", async () => {
    const onTheWeb = await backedUpWorkspaceOnTheWeb([NEWER_BACKUP]);
    const { world } = onTheWeb;
    const root = openBackupPage(onTheWeb);
    await until(() => buttonsDrawn(root, "Download") === 1);

    buttonLabelled(root, "Download").click();
    await until(() => buttonsDrawn(root, "Download started") === 1);

    expect(world.shell.exportsReserved).toEqual(["snap-new"]);
    const frame = [...document.querySelectorAll("iframe")].find((candidate) =>
      candidate.src.includes("/api/workspace/backups/export?export=export-1"),
    );
    expect(frame?.hidden).toBe(true);
    // The frame is at the address the workspace's own routes answer at: the
    // one the reservation itself was sent to.
    const reservation = world.gateway.sent.find(
      (request) =>
        request.method === "POST" &&
        request.url.endsWith("/api/workspace/backups/export"),
    );
    expect(reservation).toBeDefined();
    expect(frame?.src).toBe(`${reservation?.url}?export=export-1`);
  });

  it("says on the row why a download was not prepared", async () => {
    const onTheWeb = await backedUpWorkspaceOnTheWeb([NEWER_BACKUP]);
    onTheWeb.world.shell.exportRefusal = { status: 409, code: "EXPORT_RUNNING" };
    const root = openBackupPage(onTheWeb);
    await until(() => buttonsDrawn(root, "Download") === 1);

    buttonLabelled(root, "Download").click();
    const failure = await shown(root, "[data-download-failure]");

    expect(failure.textContent).toContain(
      "Another download of this workspace's backups is being prepared.",
    );
    expect(buttonLabels(root)).toContain("Download failed");
  });

  it("takes a backup now and changes how often backups run, through the workspace's own routes", async () => {
    const onTheWeb = await backedUpWorkspaceOnTheWeb();
    const { world } = onTheWeb;
    const root = openBackupPage(onTheWeb);

    (await shown<HTMLButtonElement>(root, "#backup-now-btn")).click();
    await until(() => world.shell.backupRunsAsked === 1);
    await until(() => {
      m.redraw.sync();
      return (
        root.querySelector<HTMLButtonElement>("#backup-now-btn")?.disabled ===
        true
      );
    });

    const select = await shown<HTMLSelectElement>(
      root,
      "#backup-interval-select",
    );
    expect([...select.options].map((option) => option.value)).toEqual([
      "3600",
      "21600",
      "86400",
    ]);
    choose(select, "86400");
    // The select keeps what was chosen while the workspace writes it.
    expect(
      root.querySelector<HTMLSelectElement>("#backup-interval-select")?.value,
    ).toBe("86400");
    await until(() => world.shell.intervalSeconds === 86_400);
  });

  it("shows an interval the page does not offer as a choice of its own", async () => {
    const onTheWeb = await backedUpWorkspaceOnTheWeb();
    onTheWeb.world.shell.intervalSeconds = 1800;
    const root = openBackupPage(onTheWeb);

    const select = await shown<HTMLSelectElement>(
      root,
      "#backup-interval-select",
    );

    expect(
      [...select.options].map((option) => [option.value, option.textContent]),
    ).toContainEqual(["1800", "Every 30 minutes"]);
    expect(select.value).toBe("1800");
  });

  it("keeps the switch, and says the workspace must be updated, for one from before workspaces listed their backups", async () => {
    const root = openBackupPage(await workspaceFromBeforeBackupLists());

    const line = await shown(root, "#backup-too-old");

    expect(line.textContent).toBe(BACKUPS_LISTED_AFTER_UPDATE_SENTENCE);
    expect(root.querySelector("#backup-configure-toggle-btn")).not.toBeNull();
    expect(root.textContent).not.toContain("Recent backups");
  });

  it("offers no storage of the user's own, and gives no reason, while nobody has said whether the workspace's account needs a master password for it", async () => {
    const onTheWeb = await workspaceFromBeforeBackupLists();
    // The account has a master password, so the answer would be that it
    // needs none: the workspace gives no list for that answer to come with.
    await onTheWeb.browser.setMasterPassword();
    const root = openBackupPage(onTheWeb);
    await shown(root, "#backup-too-old");

    (await shown(root, "#backup-configure-toggle-btn")).click();
    const ownStorage = await shown<HTMLOptionElement>(
      root,
      '#backup-provider-select option[value="API_KEY"]',
    );

    expect(ownStorage.disabled).toBe(true);
    expect(
      root.querySelector("#backup-own-storage-needs-master-password"),
    ).toBeNull();
  });

  it("says a workspace that does not answer must be started, in place of a switch that could not work", async () => {
    const { world, browser, workspaceId, open } = await workspaceOnTheWeb();
    world.shell.destination = "IMBUE_CLOUD";
    world.gateway.isUp = false;
    browser.platform.workspace.routes.forgetStatus(workspaceId);
    const root = open("backup");

    const line = await shown(root, "#backup-unread");

    expect(line.textContent).toBe(WORKSPACE_NOT_ANSWERING_LINE);
    expect(root.querySelector("#backup-configure-toggle-btn")).toBeNull();
    expect(root.querySelector("#backup-now-btn")).toBeNull();
  });

  it("draws the Backup page of a workspace that did not answer once it answers again", async () => {
    const { world, browser, workspaceId, open } = await workspaceOnTheWeb();
    world.shell.destination = "IMBUE_CLOUD";
    world.gateway.isUp = false;
    browser.platform.workspace.routes.forgetStatus(workspaceId);
    const root = open("backup");
    await shown(root, "#backup-unread");
    const readings = browser.platform.workspace.readings;
    readings.refresh(workspaceId);
    await until(() => readings.backupsOf(workspaceId)?.isCurrent !== true);
    m.redraw.sync();

    world.gateway.isUp = true;
    readings.refresh(workspaceId);

    await shown(root, "#backup-configure-toggle-btn");
    expect(root.querySelector("#backup-unread")).toBeNull();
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
  it("shows the account's choice on reporting its errors, and stores a change of it with the account", async () => {
    const { world, browser } = await workspaceOnTheWeb();
    const storedAnswer = (): unknown =>
      (
        world.connector.documents.get("settings/default")?.["metadata"] as
          | Record<string, unknown>
          | undefined
      )?.["web_error_reporting_enabled"];
    vi.spyOn(m.route, "get").mockReturnValue(
      `/settings?account=${OWNER_USER_ID}&tab=account`,
    );
    const root = mountInBody(() => m(SettingsPage));
    cleanups.push(() => m.mount(root, null));
    const toggle = await shown<HTMLInputElement>(
      root,
      "#web-report-errors-toggle",
    );
    await until(() => !toggle.disabled);
    // An account that never answered is one whose errors wait for its yes.
    expect(toggle.checked).toBe(false);
    expect(await browser.platform.errorReports.ask()).toMatchObject({ kind: "UNANSWERED" });

    toggle.click();

    await until(() => storedAnswer() === true);
    expect(await browser.platform.errorReports.ask()).toMatchObject({
      kind: "SEND",
    });

    toggle.click();

    // A no holds before the connector has stored it.
    expect(await browser.platform.errorReports.ask()).toEqual({ kind: "DROP" });
    await until(() => storedAnswer() === false);
  });

  it("offers the channel a new workspace is created on, keeps the choice in the browser, and claims the next workspace on it", async () => {
    const { world, browser, workspaceId } = await workspaceOnTheWeb();
    // The stand-in workspace holds no update settings until the tab that
    // finds it without gives it some, with the channel the browser is on
    // then.
    await until(() => world.shell.updateSettings !== null);
    const root = mountSettings(ACCOUNT_TAB);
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

  it("keeps the channel select at its own width beside the note, and puts it under the note on a phone", async () => {
    const { world } = await workspaceOnTheWeb();
    await until(() => world.shell.updateSettings !== null);
    // A flex row squeezes an item that may shrink until its text is cut.
    const wide = mountSettings(ACCOUNT_TAB);
    const wideSelect = await shown<HTMLSelectElement>(wide, "#new-workspace-channel");
    expect(wideSelect.parentElement?.classList.contains("shrink-0")).toBe(true);
    expect(wideSelect.parentElement?.parentElement?.classList.contains("flex-col")).toBe(false);
    m.mount(wide, null);

    setPhoneLayoutForTests(true);
    cleanups.push(() => setPhoneLayoutForTests(null));
    const phone = mountSettings(ACCOUNT_TAB);
    const phoneSelect = await shown<HTMLSelectElement>(phone, "#new-workspace-channel");
    expect(phoneSelect.parentElement?.parentElement?.classList.contains("flex-col")).toBe(true);
  });
});

describe("the Account tab on the web", () => {
  it("is the tab Settings opens on, beside Workspace & apps alone, and shows the signed-in account's card with no rail", async () => {
    await workspaceOnTheWeb();
    // An address that names no tab: the web keeps no settings of the app's own to open on.
    const root = mountSettings("");
    await shown(root, "#account-profile");

    const tabs = [...root.querySelectorAll<HTMLElement>('[role="tab"]')];
    expect(tabs.map((tab) => [tab.textContent?.trim(), tab.getAttribute("aria-selected")])).toEqual([
      ["Account", "true"],
      ["Workspace & apps", "false"],
    ]);
    expect(root.querySelector("#settings-account")).not.toBeNull();
    expect(root.querySelector("nav")).toBeNull();
    expect(root.querySelector("#account-email")?.textContent).toBe(OWNER_EMAIL);
    expect(root.querySelector("#master-password-section")).not.toBeNull();
    expect(buttonLabels(root)).toContain("Log out");
    // The web has no other state of the tab: a browser with no session never gets as far as Settings.
    expect(root.querySelector("#settings-local-account")).toBeNull();
    expect(root.querySelector("#settings-signed-out-account")).toBeNull();
    expect(root.querySelector("#settings-add-account")).toBeNull();
  });

  it("leaves no element with the id \"null\" when Settings goes from the Account tab to a workspace's page", async () => {
    const { workspaceId } = await workspaceOnTheWeb();
    const root = mountSettings(ACCOUNT_TAB);
    await shown(root, "#settings-account");

    vi.spyOn(m.route, "get").mockReturnValue(
      `/settings?account=${OWNER_USER_ID}&workspace=${workspaceId}&tab=workspace&group=general`,
    );
    await shown(root, "#rename-section");

    // Mithril redraws one pane into the other's element where both are the same tag, and an id it only takes
    // away is left on the element as the text "null".
    expect(root.querySelector("#settings-account")).toBeNull();
    expect(root.querySelector('[id="null"]')).toBeNull();
  });

  it("draws no Providers section, and nothing that points at this computer", async () => {
    const { browser } = await workspaceOnTheWeb();
    // The web's own providers frame names the account's Imbue Cloud, which is still no section of the tab.
    expect(browser.stores.providers.accounts.map((entry) => entry.user_id)).toEqual([OWNER_USER_ID]);
    const root = mountSettings(ACCOUNT_TAB);
    await shown(root, "#account-profile");

    expect(root.querySelector("#account-providers")).toBeNull();
    expect(root.querySelector("#computer-providers")).toBeNull();
    expect(root.querySelector("#account-add-connection")).toBeNull();
    expect(root.querySelector("[data-provider-name]")).toBeNull();
    expect(root.textContent).not.toContain("Providers");
    expect(root.textContent).not.toContain("This computer");
    // The channel for new workspaces keeps its place under the card.
    expect(root.querySelector("#settings-new-workspaces")).not.toBeNull();
  });

  it("opens from an address that still names the tab Accounts", async () => {
    await workspaceOnTheWeb();
    const root = mountSettings(`&tab=accounts&settings_account=${OWNER_USER_ID}`);

    await shown(root, "#account-profile");

    expect(root.querySelector('[role="tab"][aria-selected="true"]')?.textContent?.trim()).toBe("Account");
  });

  it("saves a new name at the connector with the browser's session, shows it at once, and the accounts store follows", async () => {
    const { world, browser } = await workspaceOnTheWeb();
    const root = mountSettings(ACCOUNT_TAB);
    const field = await shown<HTMLInputElement>(root, "#profile-name");
    const save = await shown<HTMLButtonElement>(root, "#profile-name-save");
    expect(field.value).toBe("");
    expect(save.disabled).toBe(true);

    type(field, "Olive Owner");
    expect(root.querySelector<HTMLButtonElement>("#profile-name-save")?.disabled).toBe(false);
    root.querySelector<HTMLFormElement>("#profile-name-form")?.requestSubmit();

    await until(() => world.connector.displayName === "Olive Owner");
    const write = world.connector.sent.find(
      (request) => request.method === "PUT" && request.path === "/accounts/api/profile",
    );
    expect(write?.body).toEqual({ display_name: "Olive Owner" });
    await until(() => {
      m.redraw.sync();
      return root.querySelector<HTMLButtonElement>("#profile-name-save")?.textContent === "Save";
    });
    expect(root.querySelector<HTMLInputElement>("#profile-name")?.value).toBe("Olive Owner");
    expect(root.querySelector<HTMLButtonElement>("#profile-name-save")?.disabled).toBe(true);
    expect(root.querySelector("#profile-refusal")).toBeNull();
    expect(root.querySelector("#profile-error")).toBeNull();
    // The browser's session is read again, which is what gives the accounts frame the new name.
    await until(() => browser.stores.accounts.accounts[0]?.display_name === "Olive Owner");
  });

  it("shows the connector's own sentence under the field for a name it refuses, and keeps what was typed", async () => {
    const { world } = await workspaceOnTheWeb();
    const root = mountSettings(ACCOUNT_TAB);
    const field = await shown<HTMLInputElement>(root, "#profile-name");
    // The field stops at the connector's limit, so a longer name can only come from a page that disagrees with it.
    expect(field.maxLength).toBe(80);
    const tooLong = "x".repeat(81);

    type(field, tooLong);
    root.querySelector<HTMLFormElement>("#profile-name-form")?.requestSubmit();

    const refusal = await shown(root, "#profile-refusal");
    expect(refusal.textContent).toContain("Display name must be at most 80 characters");
    expect(buttonLabels(refusal)).toEqual([]);
    expect(root.querySelector<HTMLInputElement>("#profile-name")?.value).toBe(tooLong);
    expect(world.connector.displayName).toBeNull();
  });

  it("draws the account's picture once it has one, and takes it away again from Remove photo", async () => {
    const { world, browser } = await workspaceOnTheWeb();
    const root = mountSettings(ACCOUNT_TAB);
    const monogram = await shown(root, "#profile-picture");
    expect(monogram.tagName).toBe("SPAN");
    expect(monogram.textContent).toBe(OWNER_EMAIL.slice(0, 1).toUpperCase());
    expect(root.querySelector("#profile-picture-remove")).toBeNull();
    expect(buttonLabels(root)).toContain("Change photo");

    // The crop dialog is Cropper.js's to draw; what it hands back is sent as the platform sends any picture.
    const picture = new Blob([new Uint8Array([0xff, 0xd8, 0xff])], { type: "image/jpeg" });
    const set = await browser.platform.account.profile.setPicture(OWNER_USER_ID, picture);
    expect(set.ok).toBe(true);
    expect(world.connector.uploadedPictures).toEqual([picture]);

    await until(() => {
      m.redraw.sync();
      return root.querySelector("#profile-picture")?.tagName === "IMG";
    });
    expect(root.querySelector<HTMLImageElement>("#profile-picture")?.getAttribute("src")).toBe(
      world.connector.profilePictureUrl,
    );
    expect(root.querySelector<HTMLImageElement>("#profile-picture")?.style.width).toBe("64px");

    buttonLabelled(root, "Remove photo").click();

    await until(() => world.connector.profilePictureUrl === null);
    expect(world.connector.lines()).toContain("DELETE /accounts/api/profile/picture");
    await until(() => {
      m.redraw.sync();
      return root.querySelector("#profile-picture")?.tagName === "SPAN";
    });
    expect(root.querySelector("#profile-picture-remove")).toBeNull();
  });

  it("falls back to the monogram when the account's picture cannot be loaded", async () => {
    const { world, browser } = await workspaceOnTheWeb();
    world.connector.profilePictureUrl = "https://pictures.example/gone.jpg";
    await browser.platform.account.profile.setDisplayName(OWNER_USER_ID, "Olive Owner");
    await until(() => browser.stores.accounts.accounts[0]?.profile_picture_url === "https://pictures.example/gone.jpg");
    const root = mountSettings(ACCOUNT_TAB);
    const picture = await shown<HTMLImageElement>(root, "img#profile-picture");

    picture.dispatchEvent(new Event("error"));
    m.redraw.sync();

    const fallback = root.querySelector<HTMLElement>("#profile-picture");
    expect(fallback?.tagName).toBe("SPAN");
    expect(fallback?.textContent).toBe("O");
    // The account still has a picture, which may load another time: Remove photo stays.
    expect(root.querySelector("#profile-picture-remove")).not.toBeNull();
  });
});
