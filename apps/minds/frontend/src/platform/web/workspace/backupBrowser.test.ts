// A workspace's backups on the web: the workspace's own list, and a download
// the workspace reserves and a frame of the page then fetches.

import { describe, expect, it } from "vitest";
import { forwardedResponse } from "../../../testing";
import {
  FakeBackupWorkspace,
  GET_SNAPSHOTS,
  POST_EXPORT,
} from "../../workspace/backups.testing";
import {
  BACKUPS_LISTED_AFTER_UPDATE_SENTENCE,
  PREVIOUS_STORAGE_DOWNLOAD_SENTENCE,
  createWebBackupBrowser,
} from "./backupBrowser";
import type { OwnerReach } from "./reach";
import { createRouteOnly } from "./routeOnly";

const WORKSPACE_ID = "agent-0123456789abcdef0123456789abcdef";
const SHELL_ORIGIN = "https://system-interface-ab12.alpha.share.example";

const OWNER: OwnerReach = {
  isOwner: true,
  address: {
    hostId: "host-1",
    domain: "alpha.share.example",
    entryLabel: "system-interface-ab12",
  },
  shellOrigin: SHELL_ORIGIN,
  isShellReady: true,
  serviceLabels: {},
  gatewayOrigin: null,
  machineOrigin: null,
};

function world(
  owner: OwnerReach = OWNER,
  isMasterPasswordNeededForOwnStorage = false,
) {
  const workspace = new FakeBackupWorkspace();
  const asked: string[] = [];
  const browser = createWebBackupBrowser({
    routes: workspace.routes,
    routeOnly: createRouteOnly(workspace.routes),
    reach: {
      ensureOwner: (workspaceId) => {
        asked.push(workspaceId);
        return Promise.resolve(owner);
      },
    },
    isMasterPasswordNeededForOwnStorage: () =>
      Promise.resolve(isMasterPasswordNeededForOwnStorage),
  });
  return { workspace, browser, asked };
}

function reserved(exportId: string): Response {
  return forwardedResponse(
    {
      export_id: exportId,
      path: `/api/workspace/backups/export?export=${exportId}`,
      total_size_bytes: null,
    },
    201,
  );
}

describe("listing a workspace's backups on the web", () => {
  it("is the workspace's own list", async () => {
    const { workspace, browser } = world();
    workspace.answer(
      GET_SNAPSHOTS,
      forwardedResponse({
        snapshots: [{ snapshot_id: "snap-1", time: "2026-11-28T00:00:00Z" }],
      }),
    );

    expect(await browser.list(WORKSPACE_ID, { limit: 5 })).toMatchObject({
      ok: true,
      body: {
        is_configured: true,
        snapshots_total: 1,
        is_master_password_needed_for_own_storage: false,
      },
    });
  });

  it("says with the list that storage of the user's own needs a master password, where this client knows it does", async () => {
    const { workspace, browser } = world(OWNER, true);
    workspace.answer(GET_SNAPSHOTS, forwardedResponse({ snapshots: [] }));

    expect(await browser.list(WORKSPACE_ID, { limit: 5 })).toMatchObject({
      ok: true,
      body: { is_master_password_needed_for_own_storage: true },
    });
  });

  it("says a workspace from before it listed its backups must be updated, and asks it nothing", async () => {
    const { workspace, browser } = world();
    workspace.status = () =>
      forwardedResponse({
        schema: 1,
        template_ref: "minds-v1.2.3",
        operations: ["backups.read"],
        compatibility: 1,
      });

    expect(await browser.list(WORKSPACE_ID, { limit: 5 })).toMatchObject({
      ok: false,
      body: {
        code: "NEEDS_DESKTOP_UPDATE",
        error: BACKUPS_LISTED_AFTER_UPDATE_SENTENCE,
      },
    });
    expect(workspace.lines).toEqual([]);
  });

  it("says a workspace that cannot be asked what it serves could not be reached", async () => {
    const { workspace, browser } = world();
    workspace.status = "UNANSWERED";

    expect(await browser.list(WORKSPACE_ID, { limit: 5 })).toMatchObject({
      ok: false,
      body: { code: "WORKSPACE_UNREACHABLE" },
    });
  });
});

describe("downloading a backup on the web", () => {
  it("has the workspace reserve the download, and names the frame that fetches it at the workspace's own address", async () => {
    const { workspace, browser, asked } = world();
    workspace.answer(POST_EXPORT, reserved("export-9"));

    const download = await browser.download(WORKSPACE_ID, "snap-1", null);

    expect(download).toEqual({
      kind: "FRAME",
      url: `${SHELL_ORIGIN}/api/workspace/backups/export?export=export-9`,
    });
    expect(workspace.bodiesOf(POST_EXPORT)).toEqual([
      { snapshot_id: "snap-1" },
    ]);
    expect(asked).toEqual([WORKSPACE_ID]);
  });

  it("is the workspace's refusal, under its code, when it reserves nothing", async () => {
    const { workspace, browser, asked } = world();
    workspace.answer(
      POST_EXPORT,
      forwardedResponse(
        { detail: "another export runs", code: "EXPORT_RUNNING" },
        409,
      ),
    );

    expect(await browser.download(WORKSPACE_ID, "snap-1", null)).toMatchObject({
      kind: "FAILED",
      failure: { body: { code: "EXPORT_RUNNING" } },
    });
    // Nothing is fetched, so nothing asks who this browser is there.
    expect(asked).toEqual([]);
  });

  it("is a failure when this browser is not the workspace's owner there", async () => {
    const { workspace, browser } = world({
      isOwner: false,
      state: "NO_SESSION",
      detail: "the workspace's session is not carried",
    });
    workspace.answer(POST_EXPORT, reserved("export-9"));

    expect(await browser.download(WORKSPACE_ID, "snap-1", null)).toMatchObject({
      kind: "FAILED",
      failure: {
        body: {
          code: "BACKUP_WORKSPACE_UNREACHED",
          detail: "the workspace's session is not carried",
        },
      },
    });
  });

  it("leaves a backup at a previous destination to the desktop app, and asks the workspace nothing", async () => {
    const { workspace, browser } = world();

    expect(
      await browser.download(WORKSPACE_ID, "snap-1", "archive-7"),
    ).toMatchObject({
      kind: "FAILED",
      failure: {
        body: {
          error: PREVIOUS_STORAGE_DOWNLOAD_SENTENCE,
          code: "MANAGED_FROM_DESKTOP",
        },
      },
    });
    expect(workspace.lines).toEqual([]);
  });
});
