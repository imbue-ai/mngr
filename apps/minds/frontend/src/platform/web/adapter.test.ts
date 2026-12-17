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
import {
  SETTLING_SWEEP_DELAY_MS,
  UPDATE_SWEEP_INTERVAL_MS,
} from "../workspace/updateTracker";
import { encryptRecordSecrets } from "./account/recordSecrets";
import { bytesToBase64 } from "./account/secretbox";
import {
  CLAIMED_ANSWER_KEY_LINE,
  OWNER_DEFAULT_KEY,
  OWNER_EMAIL,
  OWNER_USER_ID,
  SHELL_LABEL,
  storedBundleOf,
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
import { ownStorageEnvOf, resticEnvOf } from "./workspace/fakeShell.testing";
import { createWebAdapter } from "./adapter";
import { attachmentsOf, eventOf } from "./bugReports/sentry.testing";
import { CHOICE_RECORD_KEY } from "./errorReports/choiceRecord";
import {
  MASTER_PASSWORD,
  WORLD_REPORTING,
  WebWorld,
  count,
  polled,
} from "./world.testing";
import type { Browser } from "./world.testing";

const PUT_DESTINATION = "PUT /api/workspace/backups/destination";
const GET_CREDENTIALS = "GET /api/workspace/backups/credentials";
const GET_APPS = "GET /api/workspace/apps";
const CREATE_REPOSITORY = "POST /backups/repositories";
/** The default key the connector derives once its secret has been rotated. */
const ROTATED_DEFAULT_KEY = Uint8Array.from({ length: 32 }, (_, i) => 0x40 + i);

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

function masterPasswordOf(browser: Browser) {
  return browser.platform.account.masterPassword;
}

/** What the tab keeps of the account's data key, or null. */
function tabKeyOf(browser: Browser): unknown {
  const kept = browser.tabKeys.getItem("minds-web-dek");
  return kept === null ? null : (JSON.parse(kept) as unknown);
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
    // chosen on the sign-in page, its create is made on a channel the
    // browser chooses, an account's key is the tab's unless the browser is
    // asked to remember it, what a workspace's pages may use of the user's
    // computer is kept in the account, whether its errors are reported is
    // the account's own choice, and the desktop app is downloaded from a page
    // of the connector's. A bug report is filed from the page itself, since
    // the build names where its tier reports to.
    expect(
      Object.entries(platform.capabilities).filter(([, value]) => value),
    ).toEqual([
      ["hasAccountChoicePage", true],
      ["hasMachinePermissions", true],
      ["hasServiceSignIn", true],
      ["keepsClientPermissionsInAccount", true],
      ["hasCreateChannelChoice", true],
      ["hasKeyRememberChoice", true],
      ["hasAccountReportingChoice", true],
      ["hasDesktopDownloadPage", true],
      ["hasBugReports", true],
    ]);
    expect(platform.lifecycle.creation.channelChoice?.read()).toBe("stable");
    expect(platform.span("anything", () => 7)).toBe(7);
  });

  it("reports an error only once the account has said yes, and stops when it says no", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    const { errorReports, account } = browser.platform;
    const choice = account.reportingChoice;
    if (choice === null) throw new Error("the web has the account's choice");

    expect(await choice.read(OWNER_USER_ID)).toMatchObject({ body: null });
    expect(await errorReports.ask()).toMatchObject({ kind: "UNANSWERED" });

    await choice.write(OWNER_USER_ID, true);
    expect(await errorReports.ask()).toEqual({
      kind: "SEND",
      destination: {
        dsn: WORLD_REPORTING.dsn,
        environment: "development",
        release: `minds-web@${world.connector.deployId}`,
        client: "web",
        userId: expect.stringMatching(/^[0-9a-f]{32}$/),
        tags: {},
      },
    });

    await choice.write(OWNER_USER_ID, false);
    expect(await errorReports.ask()).toEqual({ kind: "DROP" });
  });

  it("asks an account that never answered once a failure waits on its answer, until it answers or the browser is signed out", async () => {
    const world = new WebWorld();
    /** A browser whose page has a failure waiting on the account's answer. */
    const withFailureWaiting = async () => {
      const browser = await signedIn(world);
      const { errorReports, account } = browser.platform;
      const choice = account.reportingChoice;
      if (choice === null) throw new Error("the web has the account's choice");
      const asked: (string | null)[] = [];
      choice.onAsked((accountId) => asked.push(accountId));
      const answer = await errorReports.ask();
      if (answer.kind !== "UNANSWERED")
        throw new Error(`answered ${answer.kind}`);
      // Nobody is asked until a failure waits.
      expect(asked).toEqual([null]);
      return { account, choice, asked, waiting: answer.whenAnswered() };
    };

    const leaving = await withFailureWaiting();
    expect(leaving.asked).toEqual([null, OWNER_USER_ID]);
    await leaving.account.sessions.signOut(OWNER_USER_ID);
    expect(await leaving.waiting).toBe(false);
    expect(leaving.asked).toEqual([null, OWNER_USER_ID, null]);

    world.connector.isSignedIn = true;
    const answering = await withFailureWaiting();
    // A change to another setting says nothing of an answer.
    await answering.account.settingsDocument.put(OWNER_USER_ID, {
      notifications_enabled: false,
    });
    expect(answering.asked).toEqual([null, OWNER_USER_ID]);
    await answering.choice.write(OWNER_USER_ID, true);
    expect(await answering.waiting).toBe(true);
    expect(answering.asked).toEqual([null, OWNER_USER_ID, null]);
  });

  it("files a bug report straight to Sentry, with the account's address and the workspace it is about, whatever the account said of reporting its errors", async () => {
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
    const { agent_id: workspaceId, host_id: hostId } =
      world.connector.machines[0];
    // The account said that its errors may not be reported, so the page
    // reports none of its own failures.
    await browser.platform.account.reportingChoice?.write(OWNER_USER_ID, false);
    expect(await browser.platform.errorReports.ask()).toEqual({ kind: "DROP" });
    const sentBefore = world.connector.sent.length;

    const filed = await browser.platform.bugReports.file({
      description: "The rename did nothing.",
      remote_access: true,
      workspace_agent_id: workspaceId,
      include_logs: false,
      include_transcript: false,
      error_details: "Couldn't rename this workspace.\n\nHTTP 500",
    });

    expect(world.sentry.envelopes).toHaveLength(1);
    const [envelope] = world.sentry.envelopes;
    const event = eventOf(envelope);
    expect(filed).toEqual({
      ok: true,
      status: 200,
      body: { ok: true, event_id: event.event_id },
    });
    expect(new URL(envelope.url).pathname).toBe("/api/11/envelope/");
    expect(event).toMatchObject({
      message: "[bug report] The rename did nothing.",
      environment: "development",
      release: `minds-web@${world.connector.deployId}`,
      tags: { client: "web", manually_submitted: "true" },
      extra: {
        bug_report: {
          remote_access_requested: true,
          app_diagnostics: { signed_in_account_emails: [OWNER_EMAIL] },
          workspace: {
            agent_id: workspaceId,
            agent_name: "Alpha",
            host_id: hostId,
            provider_name: "imbue_cloud_owner-example-com",
          },
        },
      },
    });
    expect(attachmentsOf(envelope)).toEqual({
      "description.txt": "The rename did nothing.",
      "error-details.txt": "Couldn't rename this workspace.\n\nHTTP 500",
    });
    // A report is filed when something is wrong, which may be the
    // connector: nothing is asked of it for one.
    expect(world.connector.sent).toHaveLength(sentBefore);
  });

  it("offers no bug report in a build that names nowhere to report to", async () => {
    const platform = createWebAdapter({
      fetch: new WebWorld().connector.fetcher,
      builtReporting: null,
      reportingStorage: null,
      search: () => "",
    });

    expect(platform.capabilities.hasBugReports).toBe(false);
    expect(
      await platform.bugReports.file({
        description: "it broke",
        remote_access: false,
        workspace_agent_id: "",
        include_logs: false,
        include_transcript: false,
        error_details: "",
      }),
    ).toMatchObject({ ok: false, status: 0 });
  });

  it("learns the account's answer on reporting from every read and write of its settings", async () => {
    const world = new WebWorld();
    world.connector.documents.set("settings/default", {
      kind: "settings",
      doc_id: "default",
      state: "active",
      revision: 1,
      document_format: 1,
      metadata: { settings_format: 1, web_error_reporting_enabled: true },
    });
    const browser = await signedIn(world);
    const settingsReads = (): number =>
      count(world.connector.lines(), "GET /sync/documents/settings");

    // A change to another setting reads the document, and answers it.
    await browser.platform.account.settingsDocument.put(OWNER_USER_ID, {
      notifications_enabled: false,
    });
    const readsBefore = settingsReads();

    expect(await browser.platform.errorReports.ask()).toMatchObject({
      kind: "SEND",
    });
    expect(settingsReads()).toBe(readsBefore);
  });

  it("stores a no that was asked for and never answered when the browser next opens the account", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    const storedAnswer = (): unknown =>
      (
        world.connector.documents.get("settings/default")?.["metadata"] as
          Record<string, unknown> | undefined
      )?.["web_error_reporting_enabled"];
    await browser.platform.account.reportingChoice?.write(OWNER_USER_ID, true);
    // The page is closed before the connector has answered the no.
    world.connector.holdNext("GET /sync/documents/settings");
    void browser.platform.account.reportingChoice?.write(OWNER_USER_ID, false);
    await world.clock.advance(60_000);
    expect(storedAnswer()).toBe(true);

    const reopened = world.openBrowser("/web/", browser);
    await reopened.openAccount();

    await until(() => storedAnswer() === false);
    expect(await reopened.platform.errorReports.ask()).toEqual({
      kind: "DROP",
    });
  });

  it("keeps nothing of the account's answer on reporting once the browser is signed out", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    await browser.platform.account.reportingChoice?.write(OWNER_USER_ID, true);
    expect(browser.reportingStorage.getItem(CHOICE_RECORD_KEY)).not.toBeNull();

    await browser.platform.account.sessions.signOut(OWNER_USER_ID);

    expect(browser.reportingStorage.getItem(CHOICE_RECORD_KEY)).toBeNull();
    expect(await browser.platform.errorReports.ask()).toEqual({ kind: "DROP" });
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

describe("opening a workspace shared with the account, from the web", () => {
  it("tells the connector which account the share opens as before its frame loads", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    const shareKey = `agent-${"b".repeat(32)}`;
    const hostId = `host-${"b".repeat(32)}`;
    const link = "https://shell-1.k3j9.a1b2.us1.example.com/";
    world.connector.sharedWithMe = {
      matches: [
        { share_key: shareKey, version: 1, response: null, is_visited: false },
      ],
      shares: [
        {
          host_id: hostId,
          workspace_id: shareKey,
          share_key: shareKey,
          workspace_domain: "k3j9.a1b2.us1.example.com",
          workspace_name: "theirs",
          owner: {
            user_id: "user-owner",
            email: "olive@example.com",
            display_name: "Olive",
            profile_picture_url: null,
          },
          status: "accepted",
          granted_via: "user",
          last_seen_at: null,
          latest_grant_at: null,
          first_visited_at: null,
          last_visited_at: null,
          targets: [
            {
              app: "system_interface",
              display_name: "theirs",
              link,
              granted_via: "user",
              is_granted_as_app: false,
            },
          ],
        },
      ],
    };

    const opened = await browser.platform
      .connector(OWNER_USER_ID)
      ?.sharedWithMe.open(shareKey, null);

    expect(opened).toMatchObject({ ok: true, body: { link } });
    expect(
      world.connector.sent
        .filter((request) => request.path === "/share/confirm")
        .map((request) => [request.method, request.body]),
    ).toEqual([["POST", { link }]]);
  });
});

describe("opening the account", () => {
  it("opens an account with no master password with no question, holding the key the connector hands its owner", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();

    expect(await browser.platform.account.access.read()).toEqual({
      kind: "OPEN",
      accountId: OWNER_USER_ID,
    });

    expect(world.connector.keyBundle).toBeNull();
    expect(tabKeyOf(browser)).toEqual({
      user_id: OWNER_USER_ID,
      dek: bytesToBase64(OWNER_DEFAULT_KEY),
      is_default_key: true,
    });
    expect(await masterPasswordOf(browser).read(OWNER_USER_ID)).toEqual({
      ok: true,
      value: { state: "NOT_SET" },
    });
  });

  it("says the account could not be reached when the connector cannot hand out its key", async () => {
    const world = new WebWorld();
    world.connector.defaultKey = null;
    const browser = world.openBrowser();

    expect(await browser.platform.account.access.read()).toMatchObject({
      kind: "UNREACHABLE",
    });
    expect(await masterPasswordOf(browser).read(OWNER_USER_ID)).toMatchObject({
      ok: false,
      refusal: { kind: "DEFAULT_KEY_UNAVAILABLE" },
    });
  });

  it("opens nothing of an account whose address is not verified, and takes the browser to the page that waits for its link", async () => {
    const world = new WebWorld();
    world.connector.isEmailVerified = false;
    const browser = world.openBrowser();
    const verifyUrl = "/check-inbox?next=%2Fweb%2F";

    expect(await browser.platform.account.access.read()).toEqual({
      kind: "UNVERIFIED",
      email: OWNER_EMAIL,
      verifyUrl,
    });

    expect(browser.leftFor).toEqual([verifyUrl]);
    expect(tabKeyOf(browser)).toBeNull();
    expect(world.connector.lines()).toEqual(["GET /accounts/api/me"]);
  });

  it("opens the account once its address is verified", async () => {
    const world = new WebWorld();
    world.connector.isEmailVerified = false;
    const browser = world.openBrowser();
    await browser.platform.account.access.read();
    world.connector.isEmailVerified = true;

    expect(await browser.platform.account.access.read()).toEqual({
      kind: "OPEN",
      accountId: OWNER_USER_ID,
    });
    expect(browser.leftFor).toHaveLength(1);
  });

  it("says the account could not be reached when the connector's answer names no account, and keeps the one it holds", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    world.connector.answerNext("GET /accounts/api/me", 200, {
      signed_in: true,
    });

    expect(await browser.platform.account.access.read()).toEqual({
      kind: "UNREACHABLE",
      detail: "Imbue Studio could not read your account (HTTP 200).",
    });
    expect(browser.platform.connector(OWNER_USER_ID)).not.toBeNull();
    expect(browser.reloadCount).toBe(0);
    expect(tabKeyOf(browser)).not.toBeNull();
  });

  // Each set and change derives a key from a master password over 64 MiB,
  // which a machine busy with the other test files does not finish in the
  // default time.
  it(
    "sets a first master password from the open page, after which a second browser is asked for it",
    { timeout: 20_000 },
    async () => {
      const world = new WebWorld();
      const first = await signedIn(world);
      const masterPassword = masterPasswordOf(first);

      expect(await masterPassword.set(OWNER_USER_ID, "hunter2")).toEqual({
        ok: false,
        refusal: {
          kind: "PASSWORD_TOO_SHORT",
          message: "A master password has at least 8 characters.",
        },
      });
      expect(world.connector.keyBundle).toBeNull();

      expect(await masterPassword.set(OWNER_USER_ID, MASTER_PASSWORD)).toEqual({
        ok: true,
        value: null,
      });
      expect(world.connector.keyBundle).not.toBeNull();
      expect(await masterPassword.read(OWNER_USER_ID)).toEqual({
        ok: true,
        value: { state: "SET", removalBlockers: [] },
      });
      expect(await first.platform.account.access.read()).toEqual({
        kind: "OPEN",
        accountId: OWNER_USER_ID,
      });

      const second = world.openBrowser();
      expect(await second.platform.account.access.read()).toEqual({
        kind: "LOCKED",
        accountId: OWNER_USER_ID,
        email: OWNER_EMAIL,
      });
      expect(await masterPasswordOf(second).read(OWNER_USER_ID)).toEqual({
        ok: true,
        value: { state: "LOCKED" },
      });
      expect(
        await masterPasswordOf(second).unlock(
          OWNER_USER_ID,
          "not the password",
          false,
        ),
      ).toEqual({
        ok: false,
        refusal: {
          kind: "WRONG_PASSWORD",
          message: "That is not the account's master password.",
        },
      });
      expect(
        await masterPasswordOf(second).unlock(
          OWNER_USER_ID,
          MASTER_PASSWORD,
          false,
        ),
      ).toEqual({ ok: true, value: null });
      expect(await second.platform.account.access.read()).toMatchObject({
        kind: "OPEN",
      });
    },
  );

  it(
    "seals what the account held under its default key again when a master password is set, so every browser still reads it",
    { timeout: 20_000 },
    async () => {
      const world = new WebWorld();
      const first = await signedIn(world);
      redirectOf(
        await operationEnd(
          begun(
            await first.platform.lifecycle.creation.create({
              host_name: "Alpha",
            }),
          ),
        ),
      );
      const workspaceId = world.connector.machines[0].agent_id;

      await first.setMasterPassword();

      expect(await world.recordSecrets(first, workspaceId)).toEqual({
        payload_format: 1,
        ssh_private_key: PRIVATE_KEY_PEM,
        doorway_answer_key: CLAIMED_ANSWER_KEY_LINE,
      });
      const second = world.openBrowser();
      await second.openAccount();
      expect(await world.recordSecrets(second, workspaceId)).toEqual({
        payload_format: 1,
        ssh_private_key: PRIVATE_KEY_PEM,
        doorway_answer_key: CLAIMED_ANSWER_KEY_LINE,
      });
    },
  );

  it(
    "changes the master password from an unlocked tab with no old one, and asks no browser that holds the key for the new one",
    { timeout: 30_000 },
    async () => {
      const world = new WebWorld();
      const first = await signedIn(world);
      await first.setMasterPassword();
      const second = world.openBrowser();
      await second.openAccount();
      const change = masterPasswordOf(first).change;

      expect(await change(OWNER_USER_ID, "short")).toMatchObject({
        ok: false,
        refusal: { kind: "PASSWORD_TOO_SHORT" },
      });

      const newPassword = "a wholly different passphrase";
      expect(await change(OWNER_USER_ID, newPassword)).toEqual({
        ok: true,
        value: null,
      });

      // The second browser's page is loaded again: its key is still the
      // account's, so nothing is asked.
      expect(await second.platform.account.access.read()).toEqual({
        kind: "OPEN",
        accountId: OWNER_USER_ID,
      });
      const third = world.openBrowser();
      await third.platform.account.access.read();
      expect(
        await masterPasswordOf(third).unlock(
          OWNER_USER_ID,
          MASTER_PASSWORD,
          false,
        ),
      ).toMatchObject({ ok: false, refusal: { kind: "WRONG_PASSWORD" } });
      expect(
        await masterPasswordOf(third).unlock(OWNER_USER_ID, newPassword, false),
      ).toEqual({ ok: true, value: null });
    },
  );

  it(
    "removes the master password of an account that holds nothing only it may protect, after which every browser opens with no question",
    { timeout: 20_000 },
    async () => {
      const world = new WebWorld();
      const first = await signedIn(world);
      redirectOf(
        await operationEnd(
          begun(
            await first.platform.lifecycle.creation.create({
              host_name: "Alpha",
            }),
          ),
        ),
      );
      const workspaceId = world.connector.machines[0].agent_id;
      await first.setMasterPassword();

      expect(await masterPasswordOf(first).remove(OWNER_USER_ID)).toEqual({
        ok: true,
        value: null,
      });

      expect(world.connector.keyBundle).toBeNull();
      expect(await masterPasswordOf(first).read(OWNER_USER_ID)).toEqual({
        ok: true,
        value: { state: "NOT_SET" },
      });
      const second = world.openBrowser();
      expect(await second.platform.account.access.read()).toMatchObject({
        kind: "OPEN",
      });
      expect(await world.recordSecrets(second, workspaceId)).toEqual({
        payload_format: 1,
        ssh_private_key: PRIVATE_KEY_PEM,
        doorway_answer_key: CLAIMED_ANSWER_KEY_LINE,
      });
    },
  );

  it(
    "does not open a browser that has seen the account's master password when the connector stores none, until its owner confirms the removal",
    { timeout: 20_000 },
    async () => {
      const world = new WebWorld();
      const browser = await signedIn(world);
      await browser.setMasterPassword();
      world.connector.keyBundle = null;

      expect(await browser.platform.account.access.read()).toEqual({
        kind: "MASTER_PASSWORD_REMOVED",
        accountId: OWNER_USER_ID,
        email: OWNER_EMAIL,
      });
      expect(await masterPasswordOf(browser).read(OWNER_USER_ID)).toEqual({
        ok: true,
        value: { state: "REMOVED_ELSEWHERE" },
      });

      expect(
        await masterPasswordOf(browser).confirmRemoval(OWNER_USER_ID),
      ).toEqual({ ok: true, value: null });

      expect(await browser.platform.account.access.read()).toMatchObject({
        kind: "OPEN",
      });
      expect(await masterPasswordOf(browser).read(OWNER_USER_ID)).toEqual({
        ok: true,
        value: { state: "NOT_SET" },
      });
    },
  );

  it(
    "names what stands in the way of removing the master password, on the read and on the removal it refuses",
    { timeout: 20_000 },
    async () => {
      const world = new WebWorld();
      const browser = await signedIn(world);
      await browser.setMasterPassword();
      // What a desktop synced once the account had a master password: the
      // backup credentials of two workspaces on the user's own computer, one
      // of them destroyed since, a cloud connection, and a document of a
      // kind this build does not know.
      for (const [id, name, state] of [
        ["agent-shed", "shed", "active"],
        ["agent-barn", "", "destroyed"],
      ])
        world.connector.records.set(id, {
          host_id: `host-of-${id}`,
          agent_id: id,
          display_name: name,
          provider_kind: "docker",
          state,
          encrypted_secrets: btoa("sealed by a desktop"),
          revision: 2,
        });
      for (const key of ["connection/conn-1", "later_kind/doc-7"])
        world.connector.documents.set(key, {
          revision: 1,
          encrypted_payload: btoa("sealed by a desktop"),
        });
      const blockers = [
        {
          kind: "CONNECTION",
          id: "conn-1",
          name: "connection/conn-1",
          isDestroyed: false,
        },
        {
          kind: "WORKSPACE",
          id: "agent-shed",
          name: "shed",
          isDestroyed: false,
        },
        {
          kind: "WORKSPACE",
          id: "agent-barn",
          name: "agent-barn",
          isDestroyed: true,
        },
        {
          kind: "DOCUMENT",
          id: "later_kind/doc-7",
          name: "later_kind/doc-7",
          isDestroyed: false,
        },
      ];

      expect(await masterPasswordOf(browser).read(OWNER_USER_ID)).toEqual({
        ok: true,
        value: { state: "SET", removalBlockers: blockers },
      });
      expect(await masterPasswordOf(browser).remove(OWNER_USER_ID)).toEqual({
        ok: false,
        refusal: {
          kind: "REMOVAL_BLOCKED",
          message:
            "The master password protects material in this account, so it cannot be removed.",
          removalBlockers: blockers,
        },
      });
      expect(world.connector.keyBundle).not.toBeNull();
      // The one rekey sent is the one that set the password.
      expect(
        world.connector.lines().filter((line) => line === "POST /sync/rekey"),
      ).toHaveLength(1);
    },
  );

  it(
    "tells a browser that tried to set a first password that another one got there first, and locks it",
    { timeout: 20_000 },
    async () => {
      const world = new WebWorld();
      const late = await signedIn(world);
      await world.openBrowser().setMasterPassword();

      expect(
        await masterPasswordOf(late).set(
          OWNER_USER_ID,
          "another password entirely",
        ),
      ).toMatchObject({ ok: false, refusal: { kind: "ALREADY_SET" } });

      expect(await late.platform.account.access.read()).toMatchObject({
        kind: "LOCKED",
      });
    },
  );

  it("answers nothing about an account the browser is not signed in to, and sends nothing for it", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    const sentBefore = world.connector.lines().length;
    const masterPassword = masterPasswordOf(browser);

    for (const refused of [
      await masterPassword.read("user-other-77aa"),
      await masterPassword.set("user-other-77aa", MASTER_PASSWORD),
      await masterPassword.change("user-other-77aa", MASTER_PASSWORD),
      await masterPassword.remove("user-other-77aa"),
      await masterPassword.unlock("user-other-77aa", MASTER_PASSWORD, false),
    ])
      expect(refused).toMatchObject({
        ok: false,
        refusal: { kind: "REQUEST_FAILED", outcome: { status: 404 } },
      });
    expect(world.connector.lines()).toHaveLength(sentBefore);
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

  it("keeps out an account that no current desktop was seen of, and does not load the page again for what it is refused meanwhile", async () => {
    const world = new WebWorld();
    world.connector.isCurrentDesktopRequired = true;
    const browser = world.openBrowser();

    expect(await browser.platform.account.access.read()).toEqual({
      kind: "DESKTOP_REQUIRED",
      minimumDesktopVersion: "0.11.0",
    });
    expect(tabKeyOf(browser)).toBeNull();
    // The gate is already what the page shows: loading it again would find
    // the same, and again.
    await browser.platform.account.plan.get(OWNER_USER_ID);
    expect(browser.reloadCount).toBe(0);
  });

  it("starts the page over, at the gate, when the connector refuses an open account for a desktop that has to update", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    world.connector.isCurrentDesktopRequired = true;

    await browser.platform.account.plan.get(OWNER_USER_ID);

    expect(browser.reloadCount).toBe(1);
  });

  it("forgets the keys and leaves for the sign-in page when a sign-out on the accounts pages sent the browser to it", async () => {
    const world = new WebWorld();
    const first = await signedIn(world);
    const keptKey = first.tabKeys.getItem("minds-web-dek");
    expect(keptKey).not.toBeNull();
    world.connector.isSignedIn = false;
    // The browser used the web client before the sign-out, and still holds
    // the account's key.
    const landed = world.openBrowser("/web/signed-out");
    landed.tabKeys.setItem("minds-web-dek", keptKey as string);
    const elsewhere = world.openBrowser("/web/settings?tab=account");

    expect((await landed.platform.account.access.read()).kind).toBe(
      "SIGNED_OUT",
    );
    expect((await elsewhere.platform.account.access.read()).kind).toBe(
      "SIGNED_OUT",
    );

    expect(tabKeyOf(landed)).toBeNull();
    expect(landed.leftFor).toEqual(["/login"]);
    expect(elsewhere.leftFor).toEqual([]);
    expect(landed.reloadCount).toBe(0);
  });

  it("goes on from the signed-out address to the path of this site it names, and to the sign-in page for anything else", async () => {
    const world = new WebWorld();
    world.connector.isSignedIn = false;
    const leftForAfterLandingAt = async (
      address: string,
    ): Promise<string[]> => {
      const browser = world.openBrowser(address);
      await browser.platform.account.access.read();
      return browser.leftFor;
    };

    expect(
      await leftForAfterLandingAt(
        "/web/signed-out?next=%2Flogin%3Fnext%3D%252Faccounts%252Fauthorize%253Fstate%253Dab",
      ),
    ).toEqual(["/login?next=%2Faccounts%2Fauthorize%3Fstate%3Dab"]);
    expect(
      await leftForAfterLandingAt(
        "/web/signed-out/?next=%2Finvite%3Fstatus%3Dother_account",
      ),
    ).toEqual(["/invite?status=other_account"]);
    for (const elsewhere of [
      "https%3A%2F%2Fother.example%2Flogin",
      "%2F%2Fother.example%2Flogin",
      "%2F%5Cother.example",
      "login",
    ]) {
      expect(
        await leftForAfterLandingAt(`/web/signed-out?next=${elsewhere}`),
        elsewhere,
      ).toEqual(["/login"]);
    }
  });

  it("names the sign-in page's choice of account as where the account is switched, coming back to the page it left", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);

    expect(browser.platform.account.sessions.chooseAccountUrl()).toBe(
      "/login?choose=1&next=%2Fweb%2F",
    );
  });

  it("names the connector's download page as where the desktop app is downloaded", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);

    expect(browser.platform.account.sessions.desktopDownloadUrl()).toBe("/downloads");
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
    expect(tabKeyOf(browser)).toBeNull();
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
    expect(tabKeyOf(browser)).toBeNull();
  });

  it(
    "forgets the key the device remembered when the account is signed out, so the next sign-in is asked for the master password",
    { timeout: 20_000 },
    async () => {
      const world = new WebWorld();
      const browser = await signedIn(world);
      await browser.setMasterPassword();
      await masterPasswordOf(browser).unlock(
        OWNER_USER_ID,
        MASTER_PASSWORD,
        true,
      );

      await browser.platform.account.sessions.signOut(OWNER_USER_ID);

      world.connector.isSignedIn = true;
      expect(await browser.platform.account.access.read()).toMatchObject({
        kind: "LOCKED",
      });
    },
  );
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
      doorway_answer_key: CLAIMED_ANSWER_KEY_LINE,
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

  it(
    "claims nothing from a tab left open while a master password was set elsewhere: the connector refuses the claim for its key, and the page starts over at the gate",
    { timeout: 20_000 },
    async () => {
      const world = new WebWorld();
      const browser = await signedIn(world);
      await world.openBrowser().setMasterPassword();
      const sentBeforeTheCreate = world.connector.lines().length;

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
            error:
              "The account's key changed while the workspace was being created, so no workspace was created. Try again.",
          },
        },
      });
      // The tab sealed under the key it held and read no bundle first: the
      // one claim it sent is what found the key was no longer the account's.
      const lines = world.connector.lines().slice(sentBeforeTheCreate);
      expect(count(lines, "POST /hosts/claim")).toBe(1);
      expect(lines.slice(0, lines.indexOf("POST /hosts/claim"))).not.toContain(
        "GET /sync/bundle",
      );
      expect(world.connector.machines).toEqual([]);
      expect(browser.tabKeys.getItem("minds-web-dek")).toBeNull();
      expect(browser.reloadCount).toBe(1);
      expect(await browser.platform.account.access.read()).toMatchObject({
        kind: "LOCKED",
      });
    },
  );

  it(
    "claims nothing from a tab left open while the account's master password was removed elsewhere: the connector refuses the claim for its key, and the page starts over at the gate once",
    { timeout: 20_000 },
    async () => {
      const world = new WebWorld();
      const browser = await signedIn(world);
      await browser.setMasterPassword();
      // Nothing in the open tab has read that the connector stores no master
      // password: it still hands out the key that password protected.
      world.connector.keyBundle = null;
      const sentBeforeTheCreate = world.connector.lines().length;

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
            error:
              "The account's key changed while the workspace was being created, so no workspace was created. Try again.",
          },
        },
      });
      const lines = world.connector.lines().slice(sentBeforeTheCreate);
      expect(count(lines, "POST /hosts/claim")).toBe(1);
      // The refusal has the stored bundle read once, and no key that read
      // could answer is one to claim under again.
      expect(count(lines, "GET /sync/bundle")).toBe(1);
      expect(world.connector.machines).toEqual([]);
      expect(browser.reloadCount).toBe(1);
      expect(await browser.platform.account.access.read()).toMatchObject({
        kind: "MASTER_PASSWORD_REMOVED",
      });
    },
  );

  it(
    "claims nothing from a tab that hands out no key since the account's master password was removed elsewhere, and starts the page over at the gate",
    { timeout: 20_000 },
    async () => {
      const world = new WebWorld();
      const browser = await signedIn(world);
      await browser.setMasterPassword();
      world.connector.keyBundle = null;
      // The account's card has read that the connector stores no master
      // password, which the open page is left as it is by.
      await masterPasswordOf(browser).read(OWNER_USER_ID);
      expect(browser.reloadCount).toBe(0);
      const sentBeforeTheCreate = world.connector.lines().length;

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
        count(
          world.connector.lines().slice(sentBeforeTheCreate),
          "POST /hosts/claim",
        ),
      ).toBe(0);
      expect(browser.reloadCount).toBe(1);
      expect(await browser.platform.account.access.read()).toMatchObject({
        kind: "MASTER_PASSWORD_REMOVED",
      });
    },
  );

  it("asks the connector for nothing between the click and the claim, from a page that has listed the account's workspaces and opened the form", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    world.connector.addMachine("owner-s-workspace");
    // What a page does before a create: its feed lists the account's
    // records and machines, and its create form opens.
    browser.startFeed();
    await polled(browser);
    await browser.platform.lifecycle.creation.formOptions("", true);
    await until(() =>
      world.connector.lines().includes("GET /sync/documents/settings"),
    );
    await polled(browser);
    const sentBeforeTheCreate = world.connector.lines().length;

    redirectOf(
      await operationEnd(
        begun(
          await browser.platform.lifecycle.creation.create({ host_name: "" }),
        ),
      ),
    );

    const lines = world.connector.lines().slice(sentBeforeTheCreate);
    expect(lines[0]).toBe("POST /hosts/claim");
    const claim = world.connector.sent
      .slice(sentBeforeTheCreate)
      .find((request) => request.path === "/hosts/claim");
    // The name is the next one the held lists leave free, made for the
    // account the page holds (`owner@example.com`, with no display name).
    expect(claim?.body).toMatchObject({
      host_name: "owner-s-workspace-2",
      display_name: "Owner's Workspace 2",
    });
  });

  it("refuses a name this tab has just renamed a workspace to, with nothing sent, before the account's records are listed again", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    const machine = world.connector.addMachine("alpha");
    // The rename's own check of its name lists the records and machines, and
    // nothing lists them after it: no feed runs here.
    expect(
      await browser.platform.lifecycle.workspaces.rename(
        machine.agent_id,
        "Beta",
      ),
    ).toMatchObject({ ok: true });
    const sentBeforeTheCreate = world.connector.lines().length;

    const refused = await browser.platform.lifecycle.creation.create({
      host_name: "beta",
    });

    expect(refused).toMatchObject({ ok: false, status: 409 });
    expect(world.connector.lines().slice(sentBeforeTheCreate)).toEqual([]);
  });

  it("claims once more, under the default key read again, when the connector's secret was rotated under the open tab", async () => {
    const world = new WebWorld();
    const browser = await signedIn(world);
    world.connector.rotateDefaultKey(ROTATED_DEFAULT_KEY);

    redirectOf(
      await operationEnd(
        begun(
          await browser.platform.lifecycle.creation.create({
            host_name: "Alpha",
          }),
        ),
      ),
    );

    expect(count(world.connector.lines(), "POST /hosts/claim")).toBe(2);
    expect(world.connector.machines).toHaveLength(1);
    expect(tabKeyOf(browser)).toMatchObject({
      dek: bytesToBase64(ROTATED_DEFAULT_KEY),
      is_default_key: true,
    });
    expect(
      await world.recordSecrets(browser, world.connector.machines[0].agent_id),
    ).toEqual({
      payload_format: 1,
      ssh_private_key: PRIVATE_KEY_PEM,
      doorway_answer_key: CLAIMED_ANSWER_KEY_LINE,
    });
    expect(browser.reloadCount).toBe(0);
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
      doorway_answer_key: CLAIMED_ANSWER_KEY_LINE,
      restic_env: envText,
    });
    expect(count(world.shell.lines, GET_CREDENTIALS)).toBe(1);
    // A repository has one token: asking for it again would end the one the
    // workspace uses.
    expect(count(world.connector.lines(), CREATE_REPOSITORY)).toBe(0);
    expect(count(world.shell.lines, PUT_DESTINATION)).toBe(0);
    expect(world.shell.resticEnv).toBe(envText);
  });

  it("starts the page over at the gate when a read of a workspace's machine meets a record sealed again under a master password set elsewhere", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    const { workspaceId } = await world.createWorkspaceWithMachine(browser);
    browser.startFeed();
    await polled(browser);
    expect(
      await browser.platform.machine.requests.listKept(workspaceId),
    ).toMatchObject({ ok: true });
    // Another device sets a master password, which nothing tells the tab of:
    // the connector stores its bundle, and the record's part is under its key.
    const keyOfBundle = new Uint8Array(32).fill(7);
    const secrets = await world.recordSecrets(browser, workspaceId);
    world.connector.keyBundle = storedBundleOf(keyOfBundle);
    world.connector.writeRecord(workspaceId, {
      encrypted_secrets: await encryptRecordSecrets(keyOfBundle, secrets),
    });
    await polled(browser);

    const read = await browser.platform.machine.requests.listKept(workspaceId);

    expect(read).toMatchObject({ ok: false, body: { code: "NO_SIGNING_KEY" } });
    expect(browser.reloadCount).toBe(1);
    expect(tabKeyOf(browser)).toBeNull();
    expect(await browser.platform.account.access.read()).toMatchObject({
      kind: "LOCKED",
    });
  });

  it("writes nothing the connector refuses for the key it names, reads the tab's key again, and starts the page over at the gate", async () => {
    const { world, browser, workspaceId } = await running();
    world.shell.destination = "IMBUE_CLOUD";
    world.shell.resticEnv = resticEnvOf(
      "rest:https://backups.example.com/u/w/",
      "t-1",
    );
    const revisionBefore =
      world.connector.records.get(workspaceId)?.["revision"];
    const keyChecks = (): number =>
      count(world.connector.lines(), "GET /sync/bundle");
    const checksBefore = keyChecks();
    // The mirror's check of the tab's key is answered before a master
    // password is set elsewhere, and its write arrives after.
    const answerKeyCheck = world.connector.holdNext("GET /sync/bundle");
    browser.startFeed();
    await until(() => keyChecks() > checksBefore);
    world.connector.keyBundle = storedBundleOf(new Uint8Array(32).fill(7));
    answerKeyCheck();

    await until(() => browser.reloadCount === 1);

    expect(world.connector.lines()).toContain(
      `PUT /sync/records/by-workspace/${workspaceId}`,
    );
    expect(world.connector.records.get(workspaceId)?.["revision"]).toBe(
      revisionBefore,
    );
    expect(tabKeyOf(browser)).toBeNull();
    expect(await browser.platform.account.access.read()).toMatchObject({
      kind: "LOCKED",
    });
  });

  it("reads the default key again for a record the connector sealed again in a rotation of its secret, and mirrors under the new key", async () => {
    const { world, browser, workspaceId } = await running();
    const envText = resticEnvOf("rest:https://backups.example.com/u/w/", "t-1");
    world.shell.destination = "IMBUE_CLOUD";
    world.shell.resticEnv = envText;
    // The secret is replaced and the sweep run while the tab stays open,
    // which nothing tells it of.
    world.connector.rotateDefaultKey(ROTATED_DEFAULT_KEY);
    world.connector.sweepDefaultKeyRotation();
    expect(world.connector.records.get(workspaceId)?.["revision"]).toBe(3);

    browser.startFeed();
    await until(
      () => world.connector.records.get(workspaceId)?.["revision"] === 4,
    );
    await polled(browser);

    expect(tabKeyOf(browser)).toMatchObject({
      dek: bytesToBase64(ROTATED_DEFAULT_KEY),
      is_default_key: true,
    });
    expect(await world.recordSecrets(browser, workspaceId)).toEqual({
      payload_format: 1,
      ssh_private_key: PRIVATE_KEY_PEM,
      doorway_answer_key: CLAIMED_ANSWER_KEY_LINE,
      restic_env: envText,
    });
    expect(browser.reloadCount).toBe(0);
  });

  it("leaves a record's part that is still under the default key from before a rotation as stored, and mirrors into it once the connector has sealed it again", async () => {
    const { world, browser, workspaceId } = await running();
    const envText = resticEnvOf("rest:https://backups.example.com/u/w/", "t-1");
    world.shell.destination = "IMBUE_CLOUD";
    world.shell.resticEnv = envText;
    const sealedBefore =
      world.connector.records.get(workspaceId)?.["encrypted_secrets"];
    const writeLine = `PUT /sync/records/by-workspace/${workspaceId}`;
    const writesBefore = count(world.connector.lines(), writeLine);
    const keyReads = (): number =>
      count(world.connector.lines(), "GET /sync/default-key");
    const keyReadsBefore = keyReads();
    // The secret is replaced, and the sweep has yet to reach the account.
    world.connector.rotateDefaultKey(ROTATED_DEFAULT_KEY);

    browser.startFeed();
    // The write that named the default key from before is refused, and the
    // tab reads the key again. It makes the change once more, cannot open the
    // part with the new key, and reads the key again for that.
    await until(() => keyReads() === keyReadsBefore + 2);

    expect(tabKeyOf(browser)).toMatchObject({
      dek: bytesToBase64(ROTATED_DEFAULT_KEY),
    });
    expect(world.connector.records.get(workspaceId)).toMatchObject({
      revision: 2,
      encrypted_secrets: sealedBefore,
    });
    expect(count(world.connector.lines(), writeLine)).toBe(writesBefore + 1);
    expect(browser.reloadCount).toBe(0);

    world.connector.sweepDefaultKeyRotation();
    // The workspace answers its backup state again at its next sweep.
    await world.clock.advance(UPDATE_SWEEP_INTERVAL_MS);
    await until(
      () => world.connector.records.get(workspaceId)?.["revision"] === 4,
    );

    // The credentials are read a second time only for the workspace's next
    // answer, so the write is the one that answer led to.
    expect(count(world.shell.lines, GET_CREDENTIALS)).toBe(2);
    expect(await world.recordSecrets(browser, workspaceId)).toEqual({
      payload_format: 1,
      ssh_private_key: PRIVATE_KEY_PEM,
      doorway_answer_key: CLAIMED_ANSWER_KEY_LINE,
      restic_env: envText,
    });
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
      doorway_answer_key: CLAIMED_ANSWER_KEY_LINE,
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

  it("moves a workspace's backups to storage of the user's own, with what was typed sent to the workspace alone", async () => {
    const { world, browser, workspaceId } = await running();

    const moved = begun(
      await browser.platform.workspace.backupService.configure(workspaceId, {
        backup_provider: "API_KEY",
        api_key_env:
          "RESTIC_REPOSITORY=s3:s3.example.com/mine\nAWS_ACCESS_KEY_ID=key\n",
      }),
    );

    expect(await operationEnd(moved)).toMatchObject({
      ok: true,
      body: { outcome: "done" },
    });
    expect(world.shell.destination).toBe("OWN_STORAGE");
    expect(world.shell.resticEnv).toBe(
      ownStorageEnvOf("s3:s3.example.com/mine", { AWS_ACCESS_KEY_ID: "key" }),
    );
    expect(JSON.stringify(world.connector.lines())).not.toContain(
      "s3.example.com",
    );
  });

  it("moves a workspace from storage of the user's own to Imbue Cloud's, and turns its backups off, when a page asks", async () => {
    const { world, browser, workspaceId } = await running();
    world.shell.destination = "OWN_STORAGE";
    world.shell.resticEnv = ownStorageEnvOf("s3:s3.example.com/mine", {});
    const backups = browser.platform.workspace.backupService;

    const moved = begun(
      await backups.configure(workspaceId, {
        backup_provider: "IMBUE_CLOUD",
        api_key_env: "",
      }),
    );
    expect(await operationEnd(moved)).toMatchObject({
      ok: true,
      body: { outcome: "done" },
    });
    expect(world.shell.destination).toBe("IMBUE_CLOUD");

    expect(await backups.disable(workspaceId)).toMatchObject({ ok: true });
    expect(world.shell.destination).toBe("NONE");
  });

  it("says with a workspace's backups whether storage of the user's own needs a master password first", async () => {
    const { world, browser, workspaceId } = await running();
    world.shell.snapshots = [];
    const listing = () =>
      browser.platform.workspace.backupBrowser.list(workspaceId, { limit: 5 });

    expect(await listing()).toMatchObject({
      ok: true,
      body: { is_master_password_needed_for_own_storage: true },
    });

    await browser.setMasterPassword();

    expect(await listing()).toMatchObject({
      ok: true,
      body: { is_master_password_needed_for_own_storage: false },
    });
  });

  it("asks no master password for storage of the user's own of a workspace whose record is not an Imbue Cloud record", async () => {
    const { world, workspaceId } = await running();
    world.shell.snapshots = [];
    // A workspace a desktop runs itself and gave web access: an account
    // with no master password seals nothing into its record.
    world.connector.writeRecord(workspaceId, { provider_kind: "docker" });
    const browser = await signedIn(world);

    expect(
      await browser.platform.workspace.backupBrowser.list(workspaceId, {
        limit: 5,
      }),
    ).toMatchObject({
      ok: true,
      body: { is_master_password_needed_for_own_storage: false },
    });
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
      doorway_answer_key: CLAIMED_ANSWER_KEY_LINE,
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
      null,
    );
    expect(refused.ok).toBe(false);
    expect(world.connector.pushedGrants.size).toBe(0);

    const saved = await browser.platform.workspace.sharing.putGrants(
      subject,
      {
        workspace: { ...emptyList, emails: ["carol@example.org"] },
        services: {},
      },
      null,
    );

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

  it("gives a workspace quiet hours and an auto-update setting of its own apart from each other, and takes each away again, through the workspace's update settings", async () => {
    const { world, browser, workspaceId } = await created();
    const updates = browser.platform.workspace.updates;

    expect(await updates.setQuietHours(workspaceId, [1, 4])).toMatchObject({
      ok: true,
    });
    // Beside what is the workspace's own goes what the account holds: the
    // browser's release channel, the tier's feed as the connector names it,
    // and the account's auto-update setting and quiet hours.
    expect(world.shell.updateSettings).toEqual({
      channel: "stable",
      feed_base_url: world.connector.updateFeedBaseUrl,
      is_auto_update_enabled: false,
      window_start_hour: 2,
      window_end_hour: 5,
      window_start_hour_here: 1,
      window_end_hour_here: 4,
    });

    // An override's window is not the workspace's quiet hours, which stay.
    expect(
      await updates.setAutoUpdate(workspaceId, {
        mode: "custom_window",
        window_start_hour: 9,
        window_end_hour: 11,
      }),
    ).toMatchObject({ ok: true });
    expect(world.shell.updateSettings).toMatchObject({
      is_auto_update_enabled_here: true,
      window_start_hour_here: 1,
      window_end_hour_here: 4,
    });

    expect(await updates.setAutoUpdate(workspaceId, null)).toMatchObject({
      ok: true,
    });
    expect(world.shell.updateSettings).toMatchObject({
      is_auto_update_enabled_here: null,
      window_start_hour_here: 1,
      window_end_hour_here: 4,
    });

    expect(await updates.setQuietHours(workspaceId, null)).toMatchObject({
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

  it("changes an agent's apps, and lists and cancels the invites not used yet, at the gateway's own origin", async () => {
    const { world, browser, workspaceId } = await created();
    const answers: Record<string, unknown> = {
      PATCH: { agent: { agent_id: "visitor-1", scope: ["web"] }, revoked: null },
      GET: { invites: [{ invite_id: "invite-1", scope: ["web"] }] },
      DELETE: { cancelled: "invite-1" },
    };
    world.gateway.gatewayAnswer = (request) =>
      new Response(JSON.stringify(answers[request.method]), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    const agents = browser.platform.workspace.visitingAgents;

    expect(
      await agents.editApps(workspaceId, "visitor-1", {
        addApps: ["web"],
        removeApps: [],
      }),
    ).toMatchObject({
      ok: true,
      body: { agent: { agent_id: "visitor-1", scope: ["web"] }, revoked: null },
    });
    expect(await agents.listInvites(workspaceId)).toMatchObject({
      ok: true,
      body: { invites: [{ invite_id: "invite-1", scope: ["web"] }] },
    });
    expect(await agents.cancelInvite(workspaceId, "invite-1")).toMatchObject({
      ok: true,
    });
    expect(
      world.gateway.lines().filter((line) => line.includes("/_agent/")),
    ).toEqual([
      `PATCH ${GATEWAY_ORIGIN}/_agent/grants/visitor-1`,
      `GET ${GATEWAY_ORIGIN}/_agent/invites`,
      `DELETE ${GATEWAY_ORIGIN}/_agent/invites/invite-1`,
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
      await agents.editApps(workspaceId, "visitor-1", {
        addApps: ["web"],
        removeApps: [],
      }),
    ).toMatchObject(refusal);
    expect(await agents.listInvites(workspaceId)).toMatchObject(refusal);
    expect(await agents.cancelInvite(workspaceId, "invite-1")).toMatchObject(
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

  it("reads and changes whether a workspace's agents load their accounts' connectors through the workspace's own routes", async () => {
    const { world, browser, workspaceId } = await created();
    const connectors = browser.platform.workspace.accountConnectors;
    world.shell.cloudConnections = { is_enabled: false };

    expect(await connectors.get(workspaceId)).toEqual({
      ok: true,
      status: 200,
      body: { is_enabled: false },
    });
    expect(await connectors.put(workspaceId, true)).toEqual({
      ok: true,
      status: 200,
      body: { is_enabled: true },
    });
    expect(world.shell.cloudConnections.is_enabled).toBe(true);
    expect(world.shell.lines).toEqual(
      expect.arrayContaining([
        "GET /api/workspace/cloud-connections",
        "PUT /api/workspace/cloud-connections",
      ]),
    );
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
