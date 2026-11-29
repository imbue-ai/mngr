// The web adapter assembled over a fake connector and a fake share gateway,
// as the page the connector serves assembles it: what a browser does from
// signing in to a workspace it can act on, and what a second browser finds
// of what the first one left unfinished.

import m from "mithril";
import { beforeAll, describe, expect, it, vi } from "vitest";
import type { AccountPlanAnswer } from "../account/plan";
import { operationEnd } from "../lifecycle/operation";
import type { CreateEnd } from "../lifecycle/creation";
import type { ClientResult } from "../result";
import {
  updateTabActionsFor,
  updateTabStatusFor,
} from "../../models/updateSurfaces";
import { pickableRows } from "../../views/pages/SettingsPage";
import { newerWorkspaceSentence } from "../workspace/routes";
import type { SharingSubject } from "../workspace/sharingOperations";
import { SETTLING_SWEEP_DELAY_MS } from "../workspace/updateTracker";
import {
  CLAIMED_HOST_KEY_LINE,
  OWNER_EMAIL,
  OWNER_USER_ID,
  SHELL_LABEL,
  until,
} from "./fakeConnector.testing";
import {
  begun,
  PRIVATE_KEY_PEM,
  PUBLIC_KEY_LINE,
} from "./lifecycle/fakes.testing";
import { MANAGED_FROM_DESKTOP_LOCATION } from "./feed/rows";
import { READY_POLL_INTERVAL_MS } from "./lifecycle/context";
import { GATEWAY_ORIGIN } from "./workspace/fakeGateway.testing";
import { resticEnvOf } from "./workspace/fakeShell.testing";
import { MASTER_PASSWORD, WebWorld, count, polled } from "./world.testing";
import type { Browser } from "./world.testing";

const PUT_DESTINATION = "PUT /api/workspace/backups/destination";
const GET_CREDENTIALS = "GET /api/workspace/backups/credentials";
const GET_APPS = "GET /api/workspace/apps";
const CREATE_REPOSITORY = "POST /backups/repositories";

function redirectOf(end: ClientResult<CreateEnd>): string {
  if (!end.ok || end.body.outcome !== "done")
    throw new Error(`the create did not finish: ${JSON.stringify(end)}`);
  return end.body.redirectUrl;
}

async function signedIn(world: WebWorld): Promise<Browser> {
  const browser = world.openBrowser();
  await browser.openAccount();
  return browser;
}

// A store draws the page again when a row moves, and no page is drawn here.
// The stand-in is kept for the whole file: a workspace's update state is
// still being read when the test that began the read has ended.
beforeAll(() => {
  vi.spyOn(m, "redraw").mockImplementation(() => undefined);
});

describe("the web adapter", () => {
  it("has no computer, no state it was served with, and the web's capabilities", () => {
    const { platform } = new WebWorld().openBrowser();

    expect(platform.computer).toBeNull();
    expect(platform.readBootstrap()).toBeNull();
    expect(platform.routePrefix).toBe("/web");
    // What the web has: a workspace's permissions, through its machine's
    // signed path, and a browser to sign it in to a service with, in a
    // sandbox the connector lends. And what a desktop lacks: its account is
    // chosen on the sign-in page, and its create is made on a channel the
    // browser chooses.
    expect(
      Object.entries(platform.capabilities).filter(([, value]) => value),
    ).toEqual([
      ["hasAccountChoicePage", true],
      ["hasMachinePermissions", true],
      ["hasServiceSignIn", true],
      ["hasCreateChannelChoice", true],
    ]);
    expect(platform.lifecycle.creation.channelChoice?.read()).toBe("stable");
    expect(platform.span("anything", () => 7)).toBe(7);
  });

  it("reads the account's plan from the connector, with the backup store's count, and adds nothing of a computer's", async () => {
    const world = new WebWorld();
    const { platform } = world.openBrowser();
    world.connector.backupBytes = 30 * 1024 ** 3;

    const result = await platform.account.plan.get(OWNER_USER_ID);

    expect(result).toMatchObject({
      ok: true,
      body: {
        plan_view: {
          plan_name: "ally",
          plan_display_name: "Ally",
          is_over_storage_quota: true,
        },
        trim_status: null,
        privacy_policy_url: "",
      },
    });
    const { plan_view: view } = (result as { body: AccountPlanAnswer }).body;
    expect(
      view?.usage_rows.find((row) => row.label === "Backup storage"),
    ).toMatchObject({ used: "30.0 GB", limit: "25.0 GB" });
  });

  it("names why the connector did not answer the plan, and refuses the read of a browser that is signed out", async () => {
    const world = new WebWorld();
    const { platform } = world.openBrowser();

    world.connector.answerNext("GET /account", 500, { detail: "boom" });
    const failed = await platform.account.plan.get(OWNER_USER_ID);
    world.connector.isSignedIn = false;
    const signedOut = await platform.account.plan.get(OWNER_USER_ID);

    expect(failed).toMatchObject({
      ok: true,
      body: { plan_view: null, failure: { kind: "FAILED", detail: "boom" } },
    });
    expect(signedOut).toMatchObject({
      ok: false,
      status: 401,
      body: { reason: "NOT_SIGNED_IN" },
    });
  });

  it("answers the connector for the signed-in account alone", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();

    expect(browser.platform.connector(OWNER_USER_ID)).toBeNull();
    await browser.openAccount();

    expect(browser.platform.connector(OWNER_USER_ID)).not.toBeNull();
    expect(browser.platform.connector("someone-else")).toBeNull();
    expect(browser.platform.connector("local")).toBeNull();
  });
});

describe("opening the account", () => {
  it("asks an account with no master password to set one, and opens with it", async () => {
    const world = new WebWorld();
    const { platform } = world.openBrowser();
    const access = platform.account.access;

    expect(await access.read()).toEqual({
      kind: "LOCKED",
      accountId: OWNER_USER_ID,
      email: OWNER_EMAIL,
      hasMasterPassword: false,
    });
    expect(await access.setMasterPassword("short", false)).toMatchObject({
      isOpened: false,
    });
    expect(world.connector.keyBundle).toBeNull();

    expect(await access.setMasterPassword(MASTER_PASSWORD, false)).toEqual({
      isOpened: true,
    });
    expect(world.connector.keyBundle).not.toBeNull();
    expect(await access.read()).toEqual({
      kind: "OPEN",
      accountId: OWNER_USER_ID,
    });
  });

  it("asks a second browser for the master password the first one set", async () => {
    const world = new WebWorld();
    await signedIn(world);
    const { platform } = world.openBrowser();
    const access = platform.account.access;

    expect(await access.read()).toMatchObject({
      kind: "LOCKED",
      hasMasterPassword: true,
    });
    expect(await access.unlock("not the password", false)).toEqual({
      isOpened: false,
      error: "Wrong master password.",
    });
    expect(await access.unlock(MASTER_PASSWORD, false)).toEqual({
      isOpened: true,
    });
    expect(await access.read()).toMatchObject({ kind: "OPEN" });
  });

  // Five derivations of a key from a master password, each over 64 MiB,
  // which a machine busy with the other test files does not finish in the
  // default time.
  it(
    "changes the master password from an unlocked tab with no old one, and holds a new one to what a first one is",
    {
      timeout: 20_000,
    },
    async () => {
      const world = new WebWorld();
      const browser = await signedIn(world);
      const change = browser.platform.account.masterPassword.change;

      // No password is no choice on the web, where every account has one.
      for (const refusedPassword of ["", "short"])
        expect(await change(refusedPassword, refusedPassword)).toMatchObject({
          ok: true,
          body: {
            ok: false,
            results: [
              {
                account: OWNER_EMAIL,
                is_ok: false,
                error: "Choose a master password of at least 8 characters.",
              },
            ],
          },
        });
      const second = world.openBrowser().platform.account.access;
      await second.read();
      expect(await second.unlock(MASTER_PASSWORD, false)).toEqual({
        isOpened: true,
      });

      const newPassword = "a wholly different passphrase";
      expect(await change(newPassword, newPassword)).toMatchObject({
        ok: true,
        body: { ok: true, results: [{ account: OWNER_EMAIL, is_ok: true }] },
      });
      const third = world.openBrowser().platform.account.access;
      await third.read();
      expect(await third.unlock(MASTER_PASSWORD, false)).toMatchObject({
        isOpened: false,
      });
      expect(await third.unlock(newPassword, false)).toEqual({
        isOpened: true,
      });
    },
  );

  it("says why a tab that lost its key could not be unlocked from the home page, and unlocks it with the password", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.platform.account.access.read();
    const unlock = browser.platform.account.lockedAccounts.unlock;

    expect(await unlock(MASTER_PASSWORD)).toMatchObject({
      ok: false,
      status: 401,
      body: { error: "No master password is set yet; create one below." },
    });
    await signedIn(world);
    expect(await unlock("not the password")).toMatchObject({
      ok: false,
      status: 401,
      body: { error: "Wrong master password." },
    });
    expect(await unlock(MASTER_PASSWORD)).toMatchObject({
      ok: true,
      body: { ok: true },
    });
    expect(await browser.platform.account.access.read()).toMatchObject({
      kind: "OPEN",
    });
  });

  it("tells a browser that tried to set a first password that another one got there first", async () => {
    const world = new WebWorld();
    const late = world.openBrowser();
    await late.platform.account.access.read();
    await signedIn(world);

    expect(
      await late.platform.account.access.setMasterPassword(
        "another password entirely",
        false,
      ),
    ).toMatchObject({ isOpened: false, isMasterPasswordSet: true });
  });

  it("says where to sign in to a browser that arrives with no session, and does not load the page again", async () => {
    const world = new WebWorld();
    world.connector.isSignedIn = false;
    const browser = world.openBrowser();

    expect(await browser.platform.account.access.read()).toEqual({
      kind: "SIGNED_OUT",
      signInUrl: "/login?next=%2Fweb%2F",
    });
    expect(await browser.platform.account.access.read()).toMatchObject({
      kind: "SIGNED_OUT",
    });
    // Loading it again would find the same, and again.
    expect(browser.reloadCount).toBe(0);
  });

  it("names the sign-in page's choice of account as where the account is switched, coming back to the page it left", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);

    expect(browser.platform.account.sessions.chooseAccountUrl()).toBe(
      "/login?choose=1&next=%2Fweb%2F",
    );
  });

  it("starts the page over when the session of an open account is gone, and forgets the key it held", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    world.connector.isSignedIn = false;

    expect(await browser.platform.account.access.read()).toEqual({
      kind: "SIGNED_OUT",
      signInUrl: "/login?next=%2Fweb%2F",
    });
    expect(browser.reloadCount).toBe(1);
    world.connector.isSignedIn = true;
    expect(await browser.platform.account.access.read()).toMatchObject({
      kind: "LOCKED",
    });
  });

  it("starts the page over when the browser's session becomes another account's, and hands that account no key", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    // Another tab signed this account out and another one in. The tab's own
    // copy of the key is one no other tab can clear.
    world.connector.signedInUserId = "user-other-77aa";

    await browser.platform.account.plan.get(OWNER_USER_ID);

    expect(browser.reloadCount).toBe(1);
    // Nothing is sealed under the first account's key for the second.
    expect(
      await browser.platform.lifecycle.creation.create({ host_name: "Alpha" }),
    ).toMatchObject({ ok: false, status: 409, body: { reason: "LOCKED" } });
    expect(world.connector.lines()).not.toContain("POST /hosts/claim");
  });

  it("signs out at the connector, forgets the key, and starts the page over", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);

    const result =
      await browser.platform.account.sessions.signOut(OWNER_USER_ID);

    expect(result.ok).toBe(true);
    expect(world.connector.isSignedIn).toBe(false);
    expect(browser.reloadCount).toBe(1);
    world.connector.isSignedIn = true;
    expect(await browser.platform.account.access.read()).toMatchObject({
      kind: "LOCKED",
    });
  });
});

function rowOf(browser: Browser, workspaceId: string) {
  return browser.stores.workspaces.workspaces.find(
    (row) => row.id === workspaceId,
  );
}

describe("a create from the web", () => {
  it("claims the machine with its record and its initial data, waits for the workspace to apply them, and writes the machine's answer key alone", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);

    const operation = begun(
      await browser.platform.lifecycle.creation.create({
        host_name: "Alpha",
        region: "US-EAST-VA",
        color: "#3c3d06",
      }),
    );
    const end = await operationEnd(operation);

    const machine = world.connector.machines[0];
    expect(redirectOf(end)).toBe(`/goto/${machine.agent_id}/`);
    const claim = world.connector.sent.find(
      (request) => request.path === "/hosts/claim",
    );
    expect(claim?.body).toMatchObject({
      ssh_public_key: PUBLIC_KEY_LINE,
      host_name: "alpha",
      display_name: "Alpha",
      region: "US-EAST-VA",
      channel: "stable",
      color: "#3c3d06",
      initial_data: {
        timezone: "Europe/Berlin",
        update_settings: {
          is_auto_update_enabled: expect.any(Boolean) as unknown,
          window_start_hour: expect.any(Number) as unknown,
          window_end_hour: expect.any(Number) as unknown,
        },
        backup_destination: "IMBUE_CLOUD",
      },
    });
    // The record is the one the connector wrote with the claim. The tab
    // writes it once, with the key the machine's answers are signed with,
    // beside the workspace's key, under the account's data key.
    expect(
      world.connector.lines().filter((line) => line.includes("/sync/records/")),
    ).toEqual([`PUT /sync/records/by-workspace/${machine.agent_id}`]);
    expect(world.connector.records.get(machine.agent_id)).toMatchObject({
      revision: 2,
      device_label: "web",
      color: "#3c3d06",
    });
    expect(await world.recordSecrets(browser, machine.agent_id)).toEqual({
      payload_format: 1,
      ssh_private_key: PRIVATE_KEY_PEM,
      doorway_answer_key: CLAIMED_HOST_KEY_LINE,
    });
    // The workspace has what it was created with from its initial data: the
    // create asks how that stands, and writes no setting.
    expect(world.shell.lines).toContain("GET /api/workspace/status");
    expect(
      world.shell.lines.filter((line) => !line.startsWith("GET ")),
    ).toEqual([]);
    expect(count(world.connector.lines(), CREATE_REPOSITORY)).toBe(0);
  });

  it("fails with the workspace's own reason when it could not apply its initial data, and leaves a workspace like any other", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    world.shell.initialData = {
      state: "FAILED",
      detail: "the timezone part was refused",
      applied_at: null,
    };

    const end = await operationEnd(
      begun(
        await browser.platform.lifecycle.creation.create({
          host_name: "Alpha",
        }),
      ),
    );

    expect(end).toMatchObject({
      ok: true,
      body: {
        outcome: "failed",
        failure: {
          errorKind: "INITIAL_DATA_NOT_APPLIED",
          error:
            "The new workspace could not apply the settings it was created with: the timezone part was refused",
        },
      },
    });
    browser.startFeed();
    await polled(browser);
    const row = rowOf(browser, world.connector.machines[0].agent_id);
    expect(row?.create_attempt_state).toBeUndefined();
    expect(row?.liveness).toBe("RUNNING");
  });

  it("claims nothing from a tab left open while the master password was set anew elsewhere, and locks that tab", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    // Another client cleared the master password and set one anew: the
    // account's stored bundle now wraps another data key.
    world.connector.keyBundle = {
      ...world.connector.keyBundle,
      wrapped_dek: btoa("the wrap of another data key"),
    };

    const end = await operationEnd(
      begun(
        await browser.platform.lifecycle.creation.create({
          host_name: "Alpha",
        }),
      ),
    );

    expect(end).toMatchObject({
      ok: true,
      body: {
        outcome: "failed",
        failure: {
          error: expect.stringContaining("Unlock the account") as unknown,
        },
      },
    });
    expect(
      world.connector.sent.filter((request) => request.path === "/hosts/claim"),
    ).toEqual([]);
    expect(world.connector.machines).toEqual([]);
    expect(browser.tabKeys.getItem("minds-web-dek")).toBeNull();
    expect(await browser.platform.account.access.read()).toMatchObject({
      kind: "LOCKED",
      hasMasterPassword: true,
    });
  });

  it("is listed by a second browser as being created while its claim runs, with nothing offered on it, and as a workspace like any other afterwards", async () => {
    const world = new WebWorld();
    const first = await signedIn(world);
    const second = await signedIn(world);
    let endClaim: () => void = () => undefined;
    world.connector.onClaim = () =>
      new Promise<void>((resolve) => {
        endClaim = resolve;
      });
    const operation = begun(
      await first.platform.lifecycle.creation.create({
        host_name: "Alpha",
        color: "#3c3d06",
      }),
    );
    await until(() => world.connector.machines.length === 1);
    const workspaceId = world.connector.machines[0].agent_id;

    second.startFeed();
    await polled(second);
    first.startFeed();
    await polled(first);

    expect(rowOf(second, workspaceId)).toMatchObject({
      name: "Alpha",
      accent: "#3c3d06",
      create_attempt_state: "creating",
      is_remote: true,
    });
    expect(second.platform.workspace.updates.rows.current().updates).toEqual(
      {},
    );
    // Nothing was asked of the workspace, by either browser.
    expect(world.gateway.sent).toEqual([]);
    // The tab that sent the claim knows the machine for its own create.
    const own = rowOf(first, workspaceId);
    expect(own?.create_attempt_state).toBe("creating");
    expect(own?.is_remote).toBeUndefined();
    expect(first.platform.lifecycle.creation.resume(workspaceId)).toBe(
      operation,
    );

    endClaim();
    redirectOf(await operationEnd(operation));
    await polled(second);

    const listed = rowOf(second, workspaceId);
    expect(listed?.create_attempt_state).toBeUndefined();
    expect(listed?.is_remote).toBeUndefined();
    expect(listed?.liveness).toBe("RUNNING");
  });

  it("lists the workspace of a create that failed after its claim answered as a workspace like any other, once the create has ended", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    world.shell.initialData = { state: "NONE", detail: "", applied_at: null };
    // The workspace is still starting when the claim answers.
    world.gateway.isUp = false;
    browser.startFeed();
    await polled(browser);
    const operation = begun(
      await browser.platform.lifecycle.creation.create({ host_name: "Alpha" }),
    );
    await until(
      () =>
        browser.stores.workspaces.workspaces[0]?.create_attempt_state ===
        "creating",
    );
    const workspaceId = world.connector.machines[0].agent_id;

    world.gateway.isUp = true;
    await world.clock.advance(READY_POLL_INTERVAL_MS);
    expect(await operationEnd(operation)).toMatchObject({
      ok: true,
      body: { outcome: "failed" },
    });

    // No poll is asked for here and no time passes: the end of the create
    // is what reads the row again.
    await until(
      () => rowOf(browser, workspaceId)?.create_attempt_state === undefined,
    );
    expect(rowOf(browser, workspaceId)?.liveness).toBe("RUNNING");
  });

  it("shows nothing for a machine a desktop is creating, whose record is the bare one a lease writes", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    world.connector.addMachine("desktop-made");

    browser.startFeed();
    await polled(browser);

    expect(browser.stores.workspaces.workspaces).toEqual([]);
    expect(world.gateway.sent).toEqual([]);
  });
});

describe("a workspace's backups, from the web", () => {
  async function running(): Promise<{
    world: WebWorld;
    browser: Browser;
    workspaceId: string;
  }> {
    const world = new WebWorld();
    const browser = await signedIn(world);
    redirectOf(
      await operationEnd(
        begun(
          await browser.platform.lifecycle.creation.create({
            host_name: "Alpha",
          }),
        ),
      ),
    );
    return {
      world,
      browser,
      workspaceId: world.connector.machines[0].agent_id,
    };
  }

  /** A workspace that was destroyed, whose backup Imbue Cloud still keeps. */
  function addDestroyedWithBackup(world: WebWorld): string {
    const id = world.connector.addMachine("gone").agent_id;
    world.connector.writeRecord(id, {
      state: "destroyed",
      destroyed_at: "2026-11-01T00:00:00Z",
      device_label: "web",
    });
    world.connector.machines.pop();
    world.connector.repositories.push(id);
    return id;
  }

  it("mirrors the credentials the workspace uses into its record, beside the key the record held, and asks the connector for no storage", async () => {
    const { world, browser, workspaceId } = await running();
    const envText = resticEnvOf("rest:https://backups.example.com/u/w/", "t-1");
    world.shell.destination = "IMBUE_CLOUD";
    world.shell.resticEnv = envText;

    browser.startFeed();
    await until(
      () => world.connector.records.get(workspaceId)?.["revision"] === 3,
    );
    await polled(browser);

    expect(await world.recordSecrets(browser, workspaceId)).toEqual({
      payload_format: 1,
      ssh_private_key: PRIVATE_KEY_PEM,
      doorway_answer_key: CLAIMED_HOST_KEY_LINE,
      restic_env: envText,
    });
    expect(count(world.shell.lines, GET_CREDENTIALS)).toBe(1);
    // A repository has one token: asking for it again would end the one the
    // workspace uses.
    expect(count(world.connector.lines(), CREATE_REPOSITORY)).toBe(0);
    expect(count(world.shell.lines, PUT_DESTINATION)).toBe(0);
    expect(world.shell.resticEnv).toBe(envText);
  });

  it("archives the record's credentials under their repository once the workspace uses none", async () => {
    const { world, browser, workspaceId } = await running();
    const envText = resticEnvOf("rest:https://backups.example.com/u/w/", "t-1");
    world.shell.destination = "IMBUE_CLOUD";
    world.shell.resticEnv = envText;
    browser.startFeed();
    await until(
      () => world.connector.records.get(workspaceId)?.["revision"] === 3,
    );

    expect(
      await browser.platform.workspace.backupService.disable(workspaceId),
    ).toMatchObject({ ok: true });
    await until(
      () => world.connector.records.get(workspaceId)?.["revision"] === 4,
    );

    expect(await world.recordSecrets(browser, workspaceId)).toEqual({
      payload_format: 1,
      ssh_private_key: PRIVATE_KEY_PEM,
      doorway_answer_key: CLAIMED_HOST_KEY_LINE,
      restic_env_archived: {
        "rest:https://backups.example.com/u/w": envText,
      },
    });
  });

  it("supplies the storage a workspace awaits, with nobody asking", async () => {
    const { world, browser, workspaceId } = await running();
    world.shell.destination = "IMBUE_CLOUD";

    browser.startFeed();
    await until(() => world.shell.resticEnv !== null);

    expect(count(world.connector.lines(), CREATE_REPOSITORY)).toBe(1);
    expect(world.connector.repositories).toEqual([workspaceId]);
    expect(world.shell.resticEnv).toContain(
      `RESTIC_REPOSITORY=rest:https://backups.example.com/`,
    );
  });

  it("frees room in a full plan by deleting the oldest destroyed workspace's backup, then supplies the storage", async () => {
    const { world, browser, workspaceId } = await running();
    const gone = addDestroyedWithBackup(world);
    world.connector.repositoryLimit = 1;
    world.shell.destination = "IMBUE_CLOUD";

    browser.startFeed();
    await until(() => world.shell.resticEnv !== null);

    expect(world.connector.lines()).toContain(
      `DELETE /backups/repositories/${gone}`,
    );
    expect(world.connector.repositories).toEqual([workspaceId]);
  });

  it("leaves a workspace awaiting storage when the plan is full and has nothing to free, and says so", async () => {
    const { world, browser, workspaceId } = await running();
    world.connector.repositoryLimit = 0;
    world.shell.destination = "IMBUE_CLOUD";

    browser.startFeed();
    await until(
      () =>
        browser.platform.workspace.readings.backupsOf(workspaceId)
          ?.storageSupplyFailure != null,
    );

    expect(
      browser.platform.workspace.readings.backupsOf(workspaceId),
    ).toMatchObject({
      state: { setup: { state: "AWAITING_STORAGE" } },
      storageSupplyFailure: { outcome: "NO_ROOM" },
    });
    expect(world.shell.resticEnv).toBeNull();
    expect(count(world.shell.lines, PUT_DESTINATION)).toBe(0);
  });

  it("turns backups off and on again with the same repository, asking the connector for nothing", async () => {
    const { world, browser, workspaceId } = await running();
    const envText = resticEnvOf("rest:https://backups.example.com/u/w/", "t-1");
    world.shell.destination = "IMBUE_CLOUD";
    world.shell.resticEnv = envText;
    const backups = browser.platform.workspace.backupService;

    const off = await backups.disable(workspaceId);
    expect(off).toMatchObject({ ok: true });
    expect(world.shell.backupState()).toMatchObject({
      destination: "NONE",
      is_configured: false,
    });

    const on = begun(
      await backups.configure(workspaceId, {
        backup_provider: "IMBUE_CLOUD",
        api_key_env: "",
      }),
    );

    expect(await operationEnd(on)).toMatchObject({
      ok: true,
      body: { outcome: "done" },
    });
    expect(world.shell.resticEnv).toBe(envText);
    expect(count(world.connector.lines(), CREATE_REPOSITORY)).toBe(0);
  });

  it("refuses to name Imbue Cloud for a workspace that backs up to storage of the user's own", async () => {
    const { world, browser, workspaceId } = await running();
    world.shell.destination = "OWN_STORAGE";
    world.shell.resticEnv =
      "RESTIC_REPOSITORY=s3:s3.example.com/mine\nRESTIC_PASSWORD=p\n";

    const moved = await browser.platform.workspace.backupService.configure(
      workspaceId,
      { backup_provider: "IMBUE_CLOUD", api_key_env: "" },
    );

    expect(moved).toMatchObject({
      ok: false,
      status: 409,
      body: {
        code: "MANAGED_FROM_DESKTOP",
        error:
          "This workspace backs up to storage of your own, so its backups are managed from the Imbue Studio desktop app.",
      },
    });
    expect(count(world.shell.lines, PUT_DESTINATION)).toBe(0);
    expect(count(world.connector.lines(), CREATE_REPOSITORY)).toBe(0);
  });

  it("refuses to turn off the backups of a workspace that backs up to storage of the user's own", async () => {
    const { world, browser, workspaceId } = await running();
    world.shell.destination = "OWN_STORAGE";
    world.shell.resticEnv =
      "RESTIC_REPOSITORY=s3:s3.example.com/mine\nRESTIC_PASSWORD=p\n";

    const off =
      await browser.platform.workspace.backupService.disable(workspaceId);

    expect(off).toMatchObject({
      ok: false,
      status: 409,
      body: {
        code: "MANAGED_FROM_DESKTOP",
        error:
          "This workspace backs up to storage of your own, so its backups are managed from the Imbue Studio desktop app.",
      },
    });
    expect(count(world.shell.lines, PUT_DESTINATION)).toBe(0);
    expect(world.shell.destination).toBe("OWN_STORAGE");
  });

  it("turns no backups off for a workspace that did not say where its backups go", async () => {
    const { world, browser, workspaceId } = await running();
    world.shell.destination = "OWN_STORAGE";
    world.shell.resticEnv =
      "RESTIC_REPOSITORY=s3:s3.example.com/mine\nRESTIC_PASSWORD=p\n";
    // The read of the backup state fails once; the write would be answered.
    const answer = world.gateway.shellAnswer;
    let isReadFailed = false;
    world.gateway.shellAnswer = (request) => {
      const isStateRead =
        request.method === "GET" &&
        new URL(request.url).pathname === "/api/workspace/backups";
      if (!isStateRead || isReadFailed) return answer(request);
      isReadFailed = true;
      return new Response("the shell is unwell", { status: 500 });
    };

    const off =
      await browser.platform.workspace.backupService.disable(workspaceId);

    expect(isReadFailed).toBe(true);
    expect(await operationEnd(begun(off))).toMatchObject({
      ok: true,
      body: {
        outcome: "failed",
        error: expect.stringContaining(
          "Could not reach this workspace to turn its backups off",
        ),
      },
    });
    expect(count(world.shell.lines, PUT_DESTINATION)).toBe(0);
    expect(world.shell.destination).toBe("OWN_STORAGE");
  });

  it("refuses storage of the user's own, which is set up from the desktop app", async () => {
    const { world, browser, workspaceId } = await running();

    expect(
      await browser.platform.workspace.backupService.configure(workspaceId, {
        backup_provider: "API_KEY",
        api_key_env: "RESTIC_REPOSITORY=s3:x",
      }),
    ).toMatchObject({ ok: false, body: { code: "MANAGED_FROM_DESKTOP" } });
    expect(count(world.shell.lines, PUT_DESTINATION)).toBe(0);
  });

  it("says a restore is running, and that the change must wait, while the backup lease is held", async () => {
    const { world, browser, workspaceId } = await running();
    world.shell.destination = "IMBUE_CLOUD";
    world.shell.resticEnv = resticEnvOf("rest:https://b.example.com/u/w/", "t");
    world.shell.lease = { holder: "restore", taken_at: 1, expires_at: 2 };

    expect(
      await browser.platform.workspace.backupService.disable(workspaceId),
    ).toMatchObject({
      ok: false,
      body: {
        code: "BACKUP_OPERATION_RUNNING",
        error:
          "A restore is running in this workspace. Wait for it to finish, then try again.",
      },
    });
  });

  it("changes nothing in the record of a workspace that does not answer", async () => {
    const { world, browser, workspaceId } = await running();
    const repository = "rest:https://backups.example.com/u/w/";
    const revision = () =>
      world.connector.records.get(workspaceId)?.["revision"];
    const readBackups = () =>
      browser.platform.workspace.routes.call(workspaceId, {
        operation: "backups.read",
        method: "GET",
        path: "/api/workspace/backups",
      });
    world.shell.destination = "IMBUE_CLOUD";
    world.shell.resticEnv = resticEnvOf(repository, "t-1");
    browser.startFeed();
    await until(() => revision() === 3);

    world.gateway.isUp = false;
    const unanswered = await readBackups();
    await polled(browser);
    // The mirror takes a workspace's answers one at a time, so anything the
    // unanswered read had it write would land before this answer's write.
    const rolled = resticEnvOf(repository, "t-2");
    world.shell.resticEnv = rolled;
    world.gateway.isUp = true;
    await readBackups();
    await until(() => revision() === 4);

    expect(unanswered.reach).toBe("NOT_REACHED");
    expect(await world.recordSecrets(browser, workspaceId)).toEqual({
      payload_format: 1,
      ssh_private_key: PRIVATE_KEY_PEM,
      doorway_answer_key: CLAIMED_HOST_KEY_LINE,
      restic_env: rolled,
    });
  });
});

describe("a workspace's apps and pictures, from the web", () => {
  it("are read when the feed first finds the workspace running, and are on its row", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    redirectOf(
      await operationEnd(
        begun(
          await browser.platform.lifecycle.creation.create({
            host_name: "Alpha",
          }),
        ),
      ),
    );
    const workspaceId = world.connector.machines[0].agent_id;
    world.shell.apps = [
      {
        name: "web",
        label: "web-r4nd",
        display_name: "Web",
        is_system: false,
        icon: "",
      },
      {
        name: "terminal",
        label: "term-11aa",
        display_name: "Terminal",
        is_system: true,
        icon: "",
      },
    ];
    world.shell.wallpaper = {
      bytes: Uint8Array.from([137, 80, 78, 71]),
      contentType: "image/png",
    };

    browser.startFeed();
    await until(
      () => (rowOf(browser, workspaceId)?.wallpaper_version ?? "") !== "",
    );

    const row = rowOf(browser, workspaceId);
    // The system's own apps are part of the workspace, not apps built on it.
    expect(row?.apps).toEqual([
      { name: "web", display_name: "Web", label: "web-r4nd", icon_version: "" },
    ]);
    expect(row?.wallpaper_version).toMatch(/^[0-9a-f]{12}$/);
    const address = browser.platform.workspace.images.wallpaperUrl(
      workspaceId,
      row?.wallpaper_version ?? "",
    );
    expect(address).toMatch(/^blob:/);
    expect(world.objectUrls.get(address)?.type).toBe("image/png");
    expect(count(world.shell.lines, GET_APPS)).toBe(1);
  });

  it("are read again when the workspace is opened, and the picture it no longer has is given up", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    redirectOf(
      await operationEnd(
        begun(
          await browser.platform.lifecycle.creation.create({
            host_name: "Alpha",
          }),
        ),
      ),
    );
    const workspaceId = world.connector.machines[0].agent_id;
    world.shell.wallpaper = {
      bytes: Uint8Array.from([1, 2, 3]),
      contentType: "image/png",
    };
    browser.startFeed();
    await until(
      () => (rowOf(browser, workspaceId)?.wallpaper_version ?? "") !== "",
    );
    expect(world.objectUrls.size).toBe(1);

    world.shell.wallpaper = null;
    expect(
      await browser.platform.workspace.images.refreshWallpaper(workspaceId),
    ).toMatchObject({ ok: true });
    await polled(browser);

    expect(rowOf(browser, workspaceId)?.wallpaper_version).toBeUndefined();
    expect(world.objectUrls.size).toBe(0);
    expect(count(world.shell.lines, GET_APPS)).toBe(2);
  });

  it("are given up when the workspace is destroyed", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    redirectOf(
      await operationEnd(
        begun(
          await browser.platform.lifecycle.creation.create({
            host_name: "Alpha",
          }),
        ),
      ),
    );
    const workspaceId = world.connector.machines[0].agent_id;
    world.shell.wallpaper = {
      bytes: Uint8Array.from([1, 2, 3]),
      contentType: "image/png",
    };
    browser.startFeed();
    await until(() => world.objectUrls.size === 1);

    expect(
      await operationEnd(
        begun(await browser.platform.lifecycle.workspaces.destroy(workspaceId)),
      ),
    ).toMatchObject({ ok: true, body: { outcome: "done" } });

    expect(world.objectUrls.size).toBe(0);
    expect(
      browser.platform.workspace.images.wallpaperUrl(workspaceId, ""),
    ).toBe("");
  });
});

describe("a workspace the web can act on", () => {
  async function created(): Promise<{
    world: WebWorld;
    browser: Browser;
    workspaceId: string;
    hostId: string;
  }> {
    const world = new WebWorld();
    const browser = await signedIn(world);
    const operation = begun(
      await browser.platform.lifecycle.creation.create({ host_name: "Alpha" }),
    );
    redirectOf(await operationEnd(operation));
    const machine = world.connector.machines[0];
    return {
      world,
      browser,
      workspaceId: machine.agent_id,
      hostId: machine.host_id,
    };
  }

  /** What a page names of that workspace when it reads or writes its
   * sharing. The web has no options to read the public providers from, so
   * the subject names none. */
  function sharingSubjectOf(
    workspaceId: string,
    hostId: string,
    shellLabel: string = SHELL_LABEL,
  ): SharingSubject {
    return {
      workspaceId,
      hostId,
      ownerAccountId: OWNER_USER_ID,
      ownerAbsence: null,
      ownerFailure: null,
      granterEmail: OWNER_EMAIL,
      workspaceName: "Alpha",
      shellLabel,
      publicEmailDomains: [],
    };
  }

  it("saves its grants in the workspace and tells the connector, refusing a public mail provider by the web's own list", async () => {
    const { world, browser, workspaceId, hostId } = await created();
    const subject = sharingSubjectOf(workspaceId, hostId);
    const emptyList = { users: [], emails: [], email_domains: [] };

    const refused = await browser.platform.workspace.sharing.putGrants(
      subject,
      {
        workspace: { ...emptyList, email_domains: ["gmail.com"] },
        services: {},
      },
    );
    expect(refused.ok).toBe(false);
    expect(world.connector.pushedGrants.size).toBe(0);

    const saved = await browser.platform.workspace.sharing.putGrants(subject, {
      workspace: { ...emptyList, emails: ["carol@example.org"] },
      services: {},
    });

    expect(saved).toMatchObject({ ok: true });
    expect(world.shell.grants).toMatchObject({
      workspace: { emails: ["carol@example.org"] },
    });
    expect(world.connector.pushedGrants.has(hostId)).toBe(true);
  });

  it("names the icon of each app, the system's own among them, beside both reads of its sharing", async () => {
    const { world, browser, workspaceId, hostId } = await created();
    const icon = '<svg viewBox="0 0 24 24"><path d="M2 2h20"/></svg>';
    world.shell.apps = [
      {
        name: "web",
        label: "web-r4nd",
        display_name: "Web",
        is_system: false,
        icon,
      },
      {
        name: "terminal",
        label: "term-11aa",
        display_name: "Terminal",
        is_system: true,
        icon,
      },
      {
        name: "notes",
        label: "notes-22bb",
        display_name: "Notes",
        is_system: false,
        icon: "",
      },
    ];
    const subject = sharingSubjectOf(workspaceId, hostId);

    const local = await browser.platform.workspace.sharing.local(subject);
    const whole = await browser.platform.workspace.sharing.get(subject);

    for (const read of [local, whole]) {
      expect(read.ok).toBe(true);
      expect(read.body).toHaveProperty("service_icons", {
        web: icon,
        terminal: icon,
      });
    }
  });

  it("answers the local read of its sharing the same way whether or not it was known to be unreachable before the read", async () => {
    const { world, browser, workspaceId, hostId } = await created();
    const subject = sharingSubjectOf(workspaceId, hostId);
    world.gateway.isUp = false;

    // What is kept of the workspace says it serves the route, so the read
    // is sent and gets no answer.
    const sent = await browser.platform.workspace.sharing.local(subject);
    browser.platform.workspace.routes.forgetStatus(workspaceId);
    const unsent = await browser.platform.workspace.sharing.local(subject);

    expect(sent).toMatchObject({
      ok: true,
      body: { is_connector_pending: true },
    });
    expect(unsent).toEqual(sent);
  });

  it("answers its settings pages from its record, the signed-in account and the web's own constants", async () => {
    const { browser, workspaceId, hostId } = await created();

    const options =
      await browser.platform.workspace.settings.options(workspaceId);

    if (!options.ok) throw new Error("the settings were not answered");
    expect(options.body).toMatchObject({
      agent_id: workspaceId,
      host_id: hostId,
      name: "Alpha",
      workspace_name: "Alpha",
      has_account: true,
      account_email: OWNER_EMAIL,
      account_display_name: null,
      current_account: { user_id: OWNER_USER_ID, email: OWNER_EMAIL },
      sharing_owner_absence: null,
      // The apps come with the read of the workspace's sharing.
      app_services: [],
      service_labels: { system_interface: SHELL_LABEL },
      whole_service: "system_interface",
      grantable_email_domain: "example.com",
    });
    expect(Object.values(options.body.palette)).toContain(options.body.color);
    expect(Object.keys(options.body.palette)).toHaveLength(10);
    expect(options.body.public_email_domains).toContain("gmail.com");
    // What only a computer of the user's knows is left out.
    for (const field of [
      "is_stale",
      "accounts",
      "ssh_command",
      "service_icons",
    ])
      expect(options.body).not.toHaveProperty(field);

    expect(
      await browser.platform.workspace.settings.options("agent-unknown"),
    ).toMatchObject({ ok: false, status: 404 });
  });

  it("lists a workspace with no web access as managed from the desktop app, with no settings to open and its sharing off", async () => {
    const { world, workspaceId, hostId } = await created();
    world.connector.shares.delete(hostId);
    const second = await signedIn(world);
    second.startFeed();
    await until(() => second.stores.workspaces.workspaces.length === 1);

    const row = second.stores.workspaces.workspaces[0];
    expect(row).toMatchObject({
      id: workspaceId,
      is_remote: true,
      location: MANAGED_FROM_DESKTOP_LOCATION,
    });
    expect(pickableRows(second.stores.workspaces.workspaces)).toEqual([]);
    // A page that asked anyway is told the workspace has no address on the
    // web, which is what the Sharing page words as turned on from the
    // desktop app.
    const sharing = await second.platform.workspace.sharing.get(
      sharingSubjectOf(workspaceId, hostId, ""),
    );
    expect(sharing).toMatchObject({ ok: true, body: { enabled: false } });
  });

  it("refuses to take a workspace whose machine is still leased off the list, and leaves its record active", async () => {
    const { world, workspaceId, hostId } = await created();
    world.connector.shares.delete(hostId);
    const second = await signedIn(world);

    const removed =
      await second.platform.account.workspaceRecords.remove(hostId);

    // A record written as destroyed would have the connector release the
    // machine, so the removal asks the route that refuses a leased one.
    expect(removed).toMatchObject({
      ok: false,
      status: 409,
      body: { code: "LEASE_ACTIVE" },
    });
    expect(world.connector.records.get(workspaceId)).toMatchObject({
      state: "active",
    });
    expect(world.connector.machines).toHaveLength(1);
    // The one write of the record is the create's own, of its answer key.
    expect(
      count(
        world.connector.lines(),
        `PUT /sync/records/by-workspace/${workspaceId}`,
      ),
    ).toBe(1);
  });

  it("takes the record of a workspace with no machine off the list, which the connector keeps as destroyed", async () => {
    const { world, browser, workspaceId, hostId } = await created();
    // The machine went without its record, as a desktop's workspace has none
    // at the connector at all.
    world.connector.machines.length = 0;

    const removed =
      await browser.platform.account.workspaceRecords.remove(hostId);

    expect(removed).toMatchObject({ ok: true, body: { ok: true } });
    expect(world.connector.lines()).toContain(
      `POST /sync/records/by-workspace/${workspaceId}/retire`,
    );
    expect(world.connector.records.get(workspaceId)).toMatchObject({
      state: "destroyed",
    });
  });

  it("carries out an update action through the workspace's own routes", async () => {
    const { world, browser, workspaceId } = await created();
    browser.startFeed();
    // The update rows are read once the feed has named the workspaces this
    // browser can ask. The workspace holds no update settings until the tab
    // that finds it without gives it some, and names its channel's version
    // at the read made once it has had its minute to read it.
    await until(() => world.shell.updateSettings !== null);
    await world.clock.advance(2 * SETTLING_SWEEP_DELAY_MS);
    await until(
      () =>
        browser.platform.workspace.updates.rows.current().updates?.[workspaceId]
          ?.supported_version === world.shell.channelTemplateRef,
    );

    const skipped = await browser.platform.workspace.updates.skip(workspaceId);

    expect(skipped).toMatchObject({ ok: true });
    expect(world.shell.skippedTarget).toMatchObject({
      target_ref: world.shell.channelTemplateRef,
    });
  });

  it("gives a workspace a window of its own, and takes it away again, through the workspace's update settings", async () => {
    const { world, browser, workspaceId } = await created();
    const updates = browser.platform.workspace.updates;

    expect(
      await updates.setAutoUpdate(workspaceId, {
        mode: "custom_window",
        window_start_hour: 1,
        window_end_hour: 4,
      }),
    ).toMatchObject({ ok: true });
    // Beside what is the workspace's own goes what the account holds: the
    // browser's release channel, the tier's feed as the connector names it,
    // and the account's auto-update setting and window.
    expect(world.shell.updateSettings).toEqual({
      channel: "stable",
      feed_base_url: world.connector.updateFeedBaseUrl,
      is_auto_update_enabled: false,
      window_start_hour: 2,
      window_end_hour: 5,
      is_auto_update_enabled_here: true,
      window_start_hour_here: 1,
      window_end_hour_here: 4,
    });

    expect(await updates.setAutoUpdate(workspaceId, null)).toMatchObject({
      ok: true,
    });
    expect(world.shell.updateSettings).toMatchObject({
      is_auto_update_enabled_here: null,
      window_start_hour_here: null,
      window_end_hour_here: null,
    });
  });

  it("says a workspace it could not reach was not reached, and not that its template is too old, when its own auto-update setting is changed", async () => {
    const { world, browser, workspaceId } = await created();
    const updates = browser.platform.workspace.updates;
    const unreached = {
      ok: false,
      status: 502,
      body: { code: "OWN_AUTO_UPDATE_UNWRITTEN" },
    };
    const heldBefore = world.shell.updateSettings;
    world.gateway.isUp = false;

    // What is kept of the workspace says it serves the route, so the write
    // is sent and gets no answer.
    expect(
      await updates.setAutoUpdate(workspaceId, { mode: "manual" }),
    ).toMatchObject(unreached);
    // With nothing kept, the workspace cannot be asked what it serves.
    browser.platform.workspace.routes.forgetStatus(workspaceId);
    expect(
      await updates.setAutoUpdate(workspaceId, { mode: "manual" }),
    ).toMatchObject(unreached);
    expect(world.shell.updateSettings).toEqual(heldBefore);
  });

  it("lists, invites and revokes visiting agents at the gateway's own origin", async () => {
    const { world, browser, workspaceId } = await created();
    world.gateway.gatewayAnswer = (request) =>
      new Response(
        JSON.stringify(
          request.method === "POST"
            ? { code: "one-time", expires_at: "soon", scope: "workspace" }
            : { agents: [{ agent_id: "visitor-1" }] },
        ),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    const agents = browser.platform.workspace.visitingAgents;

    expect(await agents.list(workspaceId)).toMatchObject({
      ok: true,
      body: { agents: [{ agent_id: "visitor-1" }] },
    });
    expect(await agents.invite(workspaceId, "workspace")).toMatchObject({
      ok: true,
      body: { code: "one-time", auth_origin: GATEWAY_ORIGIN },
    });
    expect(await agents.revoke(workspaceId, "visitor-1")).toMatchObject({
      ok: true,
    });
    expect(
      world.gateway.lines().filter((line) => line.includes("/_agent/")),
    ).toEqual([
      `GET ${GATEWAY_ORIGIN}/_agent/grants`,
      `POST ${GATEWAY_ORIGIN}/_agent/invites`,
      `DELETE ${GATEWAY_ORIGIN}/_agent/grants/visitor-1`,
    ]);
  });

  it("asks the gateway of a workspace that is too new for this build nothing about its visiting agents", async () => {
    const { world, browser, workspaceId } = await created();
    world.shell.compatibility = 99;
    browser.platform.workspace.routes.forgetStatus(workspaceId);
    const agents = browser.platform.workspace.visitingAgents;
    const refusal = { ok: false, body: { reason: "NEWER_WORKSPACE" } };

    expect(await agents.list(workspaceId)).toMatchObject(refusal);
    expect(await agents.invite(workspaceId, "workspace")).toMatchObject(
      refusal,
    );
    expect(await agents.revoke(workspaceId, "visitor-1")).toMatchObject(
      refusal,
    );
    expect(
      world.gateway.lines().filter((line) => line.includes("/_agent/")),
    ).toEqual([]);
  });

  it("refuses what a workspace on a template from before the routes cannot serve, and names the desktop app", async () => {
    const { world, browser, workspaceId } = await created();
    world.shell.operations = [];
    browser.platform.workspace.routes.forgetStatus(workspaceId);

    const disabled =
      await browser.platform.workspace.backupService.disable(workspaceId);

    expect(disabled).toMatchObject({
      ok: false,
      body: { code: "NEEDS_DESKTOP_UPDATE" },
    });
    expect(
      await browser.platform.workspace.updates.setAutoUpdate(workspaceId, {
        mode: "manual",
      }),
    ).toMatchObject({ ok: false, body: { code: "NEEDS_DESKTOP_UPDATE" } });
    expect(
      await browser.platform.workspace.updates.setReleaseChannel(
        workspaceId,
        "beta",
      ),
    ).toMatchObject({ ok: false, body: { code: "NEEDS_DESKTOP_UPDATE" } });
    expect(
      await browser.platform.workspace.backupService.update(workspaceId, {
        stop_chats: false,
      }),
    ).toMatchObject({ ok: false, body: { code: "MANAGED_FROM_DESKTOP" } });
    expect(
      await browser.platform.workspace.sharing.publish(workspaceId),
    ).toMatchObject({ ok: false, body: { code: "MANAGED_FROM_DESKTOP" } });
  });
});

describe("the tab's own notices", () => {
  it("offers a reload once a workspace turns out to be newer than this build knows", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    const workspaceId = world.connector.addMachine("alpha").agent_id;
    world.connector.writeRecord(workspaceId, { device_label: "web" });
    world.gateway.session = "OWNER";
    world.shell.compatibility = 99;
    expect(browser.platform.notices.current()).toEqual([]);

    const result =
      await browser.platform.workspace.backupService.disable(workspaceId);

    expect(result).toMatchObject({
      ok: false,
      body: { code: "NEWER_WORKSPACE" },
    });
    const [notice] = browser.platform.notices.current();
    expect(notice).toMatchObject({
      key: "page-behind",
      action: { label: "Reload" },
    });
    notice.action?.run();
    expect(browser.reloadCount).toBe(1);
  });

  it("says to reload the page of a workspace its update rows found too new, offers the reload, and offers no update action", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    const workspaceId = world.connector.addMachine("alpha").agent_id;
    world.connector.writeRecord(workspaceId, { device_label: "web" });
    world.gateway.session = "OWNER";
    world.shell.compatibility = 99;
    const rowOf = () =>
      browser.platform.workspace.updates.rows.current().updates?.[workspaceId];

    browser.startFeed();
    await until(() => rowOf() !== undefined);

    const row = rowOf();
    expect(row).toMatchObject({
      availability: "UNKNOWN",
      unknown_reason: "NEWER_WORKSPACE",
    });
    const status = updateTabStatusFor(
      row,
      false,
      false,
      false,
      "",
      false,
      browser.platform.workspace.routes.gettingCurrent,
    );
    expect(status.line).toBe(newerWorkspaceSentence("RELOAD_PAGE"));
    expect(updateTabActionsFor(row, status, false, "")).toEqual([]);
    // Nothing was pressed: reading the row is what found the tab behind.
    const [notice] = browser.platform.notices.current();
    expect(notice).toMatchObject({
      key: "page-behind",
      action: { label: "Reload" },
    });
    notice.action?.run();
    expect(browser.reloadCount).toBe(1);
    expect(
      await browser.platform.workspace.updates.skip(workspaceId),
    ).toMatchObject({
      ok: false,
      body: {
        code: "NEWER_WORKSPACE",
        error: newerWorkspaceSentence("RELOAD_PAGE"),
      },
    });
    expect(count(world.shell.lines, "POST /api/workspace/update/skip")).toBe(0);
  });

  it("offers a reload once the connector has been deployed since the page was built", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    world.connector.deployId = "deploy-2";

    browser.startFeed();
    await until(() => browser.platform.notices.current().length === 1);

    expect(browser.platform.notices.current()[0].key).toBe("page-behind");
  });

  it("says once that the browser is unsupported when the workspace's session never arrives, and from then on opens the workspace in a tab at its own address", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    const workspaceId = world.connector.addMachine("alpha").agent_id;
    world.connector.writeRecord(workspaceId, { device_label: "web" });
    // The handoff runs and the gateway still names no session.
    world.gateway.session = "NONE";
    world.gateway.onFrame = () => undefined;
    const { addresses } = browser.platform.workspace;
    expect(addresses.tabUrl(workspaceId)).toBe(`/web/workspace/${workspaceId}`);

    const reached = browser.platform.workspace.routes.pathFor(
      workspaceId,
      "sharing.read",
    );
    await world.clock.advance(60_000);

    expect(await reached).toMatchObject({ path: "NOT_REACHED" });
    expect(browser.platform.notices.current().map(({ key }) => key)).toEqual([
      "browser-unsupported",
    ]);
    // The notice sends the user to a tab of the workspace's own, which is
    // not the app's page: that one frames the workspace.
    const ownAddress = addresses.frameUrl(workspaceId, null, false);
    expect(ownAddress).toMatch(/^https:\/\//);
    expect(addresses.tabUrl(workspaceId)).toBe(ownAddress);
  });
});
