// A workspace's backups on the desktop: the workspace's own list where it
// serves one and answers, this computer's restic otherwise, and the backend's
// export for every download.

import { describe, expect, it } from "vitest";
import {
  forwardedResponse,
  jsonResponse,
  olderTemplateStatusResponse,
  workspaceStatusResponse,
} from "../../../testing";
import { BACKUP_OPERATIONS } from "../../workspace/backups.testing";
import { createDesktopAdapter } from "../adapter";
import { RecordingBackend, requestLine } from "../recordingBackend.testing";

const AGENT = "agent-0123456789abcdef0123456789abcdef";
const SHELL = `/ui/api/passthrough/workspace/${AGENT}/system_interface`;
const STATUS = `GET ${SHELL}/api/workspace/status`;
const ROUTE_LIST = `GET ${SHELL}/api/workspace/backups/snapshots`;
const BACKEND_LIST = `GET /api/v1/workspaces/${AGENT}/backups?limit=5`;
const BACKEND_EXPORT = `POST /api/v1/workspaces/${AGENT}/backups/snap-1/export`;

type Answer = Response | "UNANSWERED";

function desktop(answers: Record<string, Answer>) {
  const backend = new RecordingBackend();
  backend.answer = (request) => {
    const answer = answers[requestLine(request)];
    if (answer === "UNANSWERED") throw new TypeError("Failed to fetch");
    return (answer ?? jsonResponse({ error: "no such route" }, 404)).clone();
  };
  return {
    browser: createDesktopAdapter(backend.transport).workspace.backupBrowser,
    lines: () => backend.lines(),
  };
}

const FROM_THE_BACKEND = {
  is_configured: true,
  snapshots: [
    { snapshot_id: "from-the-backend", time: "2026-11-28T00:00:00Z" },
  ],
  snapshots_total: 1,
};

function idsOf(listed: { ok: boolean; body?: unknown }): string[] {
  return listed.ok
    ? (
        listed.body as { snapshots: Array<{ snapshot_id: string }> }
      ).snapshots.map((snapshot) => snapshot.snapshot_id)
    : [];
}

describe("listing a workspace's backups on the desktop", () => {
  it("asks a workspace that lists its own backups, and not this computer", async () => {
    const { browser, lines } = desktop({
      [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
      [ROUTE_LIST]: forwardedResponse({
        snapshots: [
          { snapshot_id: "from-the-workspace", time: "2026-11-28T00:00:00Z" },
        ],
      }),
      [BACKEND_LIST]: jsonResponse(FROM_THE_BACKEND),
    });

    const listed = await browser.list(AGENT, { limit: 5 });

    expect(idsOf(listed)).toEqual(["from-the-workspace"]);
    expect(lines()).toEqual([STATUS, ROUTE_LIST]);
  });

  it("asks this computer for a workspace on a template from before it listed its backups", async () => {
    const { browser, lines } = desktop({
      [STATUS]: olderTemplateStatusResponse(),
      [BACKEND_LIST]: jsonResponse(FROM_THE_BACKEND),
    });

    const listed = await browser.list(AGENT, { limit: 5 });

    expect(idsOf(listed)).toEqual(["from-the-backend"]);
    expect(lines()).toEqual([STATUS, BACKEND_LIST]);
  });

  it("asks this computer for a workspace that cannot be asked what it serves", async () => {
    const { browser } = desktop({
      [STATUS]: "UNANSWERED",
      [BACKEND_LIST]: jsonResponse(FROM_THE_BACKEND),
    });

    expect(idsOf(await browser.list(AGENT, { limit: 5 }))).toEqual([
      "from-the-backend",
    ]);
  });

  it("asks this computer when the workspace named the route and then stopped answering", async () => {
    const { browser, lines } = desktop({
      [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
      [ROUTE_LIST]: "UNANSWERED",
      [BACKEND_LIST]: jsonResponse(FROM_THE_BACKEND),
    });

    const listed = await browser.list(AGENT, { limit: 5 });

    expect(idsOf(listed)).toEqual(["from-the-backend"]);
    expect(lines()).toContain(BACKEND_LIST);
  });

  it("keeps the workspace's own word that its backups are off", async () => {
    const { browser, lines } = desktop({
      [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
      [ROUTE_LIST]: forwardedResponse(
        { detail: "no restic.env", code: "BACKUPS_NOT_CONFIGURED" },
        409,
      ),
      [BACKEND_LIST]: jsonResponse(FROM_THE_BACKEND),
    });

    const listed = await browser.list(AGENT, { limit: 5 });

    expect(listed).toMatchObject({ ok: true, body: { is_configured: false } });
    expect(lines()).not.toContain(BACKEND_LIST);
  });
});

describe("downloading a backup on the desktop", () => {
  it("hands the page the backend's export as the file", async () => {
    const { browser, lines } = desktop({
      [BACKEND_EXPORT]: new Response("zip bytes", {
        headers: { "Content-Disposition": 'attachment; filename="alpha.zip"' },
      }),
    });

    const download = await browser.download(AGENT, "snap-1", null);

    expect(download.kind).toBe("FILE");
    expect(download.kind === "FILE" ? await download.response.text() : "").toBe(
      "zip bytes",
    );
    expect(lines()).toEqual([BACKEND_EXPORT]);
  });

  it("names a backup at a previous destination to the backend", async () => {
    const line = `${BACKEND_EXPORT}?repository=archive-7`;
    const { browser, lines } = desktop({ [line]: new Response("zip bytes") });

    expect((await browser.download(AGENT, "snap-1", "archive-7")).kind).toBe(
      "FILE",
    );
    expect(lines()).toEqual([line]);
  });

  it("is a failure with the backend's status when the export is refused", async () => {
    const { browser } = desktop({
      [BACKEND_EXPORT]: jsonResponse({ error: "boom" }, 500),
    });

    expect(await browser.download(AGENT, "snap-1", null)).toMatchObject({
      kind: "FAILED",
      failure: { ok: false, status: 500 },
    });
  });

  it("is a failure nobody answered when the backend does not answer", async () => {
    const { browser } = desktop({ [BACKEND_EXPORT]: "UNANSWERED" });

    expect(await browser.download(AGENT, "snap-1", null)).toMatchObject({
      kind: "FAILED",
      failure: { ok: false, status: 0 },
    });
  });
});
