import { describe, expect, it } from "vitest";
import { RecordingBackend } from "../recordingBackend.testing";
import { createDesktopComputerClient } from "./client";

const WORKSPACE = "agent-22";
const SYNCS = `/ui/api/workspaces/${WORKSPACE}/folder-syncs`;
const SHARED_PATHS = ["/home/me/notes", "/home/me/my work"];
const SHARED_PATHS_QUERY = "shared_path=%2Fhome%2Fme%2Fnotes&shared_path=%2Fhome%2Fme%2Fmy%20work";

function harness() {
  const backend = new RecordingBackend();
  return { backend, syncs: createDesktopComputerClient(backend.transport).folderSyncs };
}

describe("what the computer client asks the backend about a workspace's folder syncs", () => {
  it("names the shared paths on the read, so each is answered a row", async () => {
    const { backend, syncs } = harness();

    await syncs.get(WORKSPACE, SHARED_PATHS);

    expect(backend.sent.map((request) => `${request.method} ${request.path}`)).toEqual([
      `GET ${SYNCS}?${SHARED_PATHS_QUERY}`,
    ]);
  });

  it("names the shared paths on every write, whose answer takes the place of the page's rows", async () => {
    const { backend, syncs } = harness();

    await syncs.toggle(WORKSPACE, { path: "/home/me/notes", enabled: false }, SHARED_PATHS);
    await syncs.retry(WORKSPACE, { path: "/home/me/notes" }, SHARED_PATHS);
    await syncs.discardCopy(WORKSPACE, { path: "/home/me/notes" }, SHARED_PATHS);

    expect(backend.sent.map(({ method, path, body }) => ({ method, path, body }))).toEqual([
      {
        method: "POST",
        path: `${SYNCS}/toggle?${SHARED_PATHS_QUERY}`,
        body: { path: "/home/me/notes", enabled: false },
      },
      { method: "POST", path: `${SYNCS}/retry?${SHARED_PATHS_QUERY}`, body: { path: "/home/me/notes" } },
      { method: "POST", path: `${SYNCS}/discard-copy?${SHARED_PATHS_QUERY}`, body: { path: "/home/me/notes" } },
    ]);
  });

  it("sends a request that names no shared path with no query", async () => {
    const { backend, syncs } = harness();

    await syncs.get(WORKSPACE);
    await syncs.toggle(WORKSPACE, { path: "/home/me/notes", enabled: true });

    expect(backend.sent.map((request) => `${request.method} ${request.path}`)).toEqual([
      `GET ${SYNCS}`,
      `POST ${SYNCS}/toggle`,
    ]);
  });

  it("asks how much a folder holds by its path alone", async () => {
    const { backend, syncs } = harness();

    await syncs.census(WORKSPACE, { path: "/home/me/my work" });

    expect(backend.sent.map((request) => `${request.method} ${request.path}`)).toEqual([
      `GET ${SYNCS}/census?path=%2Fhome%2Fme%2Fmy%20work`,
    ]);
  });
});
