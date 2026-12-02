// A workspace's own listing of its backups, in the shape of the listing a
// page reads.

import { describe, expect, it } from "vitest";
import { forwardedResponse } from "../../testing";
import { listBackupsThroughRoutes } from "./backupBrowser";
import { FakeBackupWorkspace, GET_SNAPSHOTS } from "./backups.testing";

const WORKSPACE_ID = "agent-0123456789abcdef0123456789abcdef";

function snapshots(
  count: number,
): Array<{ snapshot_id: string; time: string }> {
  return Array.from({ length: count }, (_, index) => ({
    snapshot_id: `snap-${index}`,
    time: `2026-11-${String(28 - index).padStart(2, "0")}T00:00:00Z`,
  }));
}

describe("listBackupsThroughRoutes", () => {
  it("cuts the page asked for from the whole list, and names how many there are", async () => {
    const workspace = new FakeBackupWorkspace();
    workspace.answer(
      GET_SNAPSHOTS,
      forwardedResponse({ snapshots: snapshots(7) }),
    );

    const first = await listBackupsThroughRoutes(
      workspace.routes,
      WORKSPACE_ID,
      { limit: 5 },
    );
    const second = await listBackupsThroughRoutes(
      workspace.routes,
      WORKSPACE_ID,
      { limit: 5, offset: 5 },
    );

    expect(first).toMatchObject({
      ok: true,
      body: { is_configured: true, snapshots_total: 7, snapshots_error: null },
    });
    const idsOf = (listed: typeof first): string[] =>
      listed.ok
        ? (
            listed.body as { snapshots: Array<{ snapshot_id: string }> }
          ).snapshots.map((snapshot) => snapshot.snapshot_id)
        : [];
    expect(idsOf(first)).toEqual([
      "snap-0",
      "snap-1",
      "snap-2",
      "snap-3",
      "snap-4",
    ]);
    expect(idsOf(second)).toEqual(["snap-5", "snap-6"]);
  });

  it("lists a workspace whose backups are off as one with none set up", async () => {
    const workspace = new FakeBackupWorkspace();
    workspace.answer(
      GET_SNAPSHOTS,
      forwardedResponse(
        { detail: "no restic.env", code: "BACKUPS_NOT_CONFIGURED" },
        409,
      ),
    );

    expect(
      await listBackupsThroughRoutes(workspace.routes, WORKSPACE_ID, {
        limit: 5,
      }),
    ).toEqual({
      ok: true,
      status: 200,
      body: { is_configured: false, snapshots: [], snapshots_total: 0 },
    });
  });

  it("lists a repository the workspace could not read as a listing that says so", async () => {
    const workspace = new FakeBackupWorkspace();
    workspace.answer(
      GET_SNAPSHOTS,
      forwardedResponse(
        {
          detail: "restic snapshots failed (exit 1)",
          code: "SNAPSHOTS_UNAVAILABLE",
        },
        409,
      ),
    );

    expect(
      await listBackupsThroughRoutes(workspace.routes, WORKSPACE_ID, {
        limit: 5,
      }),
    ).toMatchObject({
      ok: true,
      body: {
        is_configured: true,
        snapshots: [],
        snapshots_error: "restic snapshots failed (exit 1)",
      },
    });
  });

  it("is the failure itself for a workspace that stopped answering", async () => {
    const workspace = new FakeBackupWorkspace();
    workspace.answer(GET_SNAPSHOTS, "UNANSWERED");

    expect(
      await listBackupsThroughRoutes(workspace.routes, WORKSPACE_ID, {
        limit: 5,
      }),
    ).toMatchObject({
      ok: false,
      body: { code: "BACKUP_WORKSPACE_UNREACHED" },
    });
  });
});
