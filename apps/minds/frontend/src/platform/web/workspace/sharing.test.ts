import { describe, expect, it } from "vitest";
import { memoryStorage } from "../../../testing";
import { createWorkspaceRoutes } from "../../workspace/routes";
import type { SavedShareLink } from "../../workspace/sharing";
import { createRouteOnly } from "./routeOnly";
import { createWebSharing } from "./sharing";

const WORKSPACE = "agent-" + "b".repeat(32);
const OTHER_WORKSPACE = "agent-" + "c".repeat(32);

const LINK: SavedShareLink = {
  url: "https://m.relay.example/",
  service_labels: { system_interface: "shell-r4nd", web: "web-r4nd" },
};

type StorageLike = Pick<Storage, "getItem" | "setItem" | "removeItem">;

/** The sharing of a page loaded over `storage`; reaching no workspace, which a kept link never needs. */
function sharingOver(storage: StorageLike) {
  const routes = createWorkspaceRoutes(
    () => () => Promise.reject(new Error("no workspace here")),
    () => null,
    "RELOAD_PAGE",
  );
  return createWebSharing(
    routes,
    createRouteOnly(routes),
    () => null,
    { iconsOf: () => Promise.resolve({}) },
    storage,
  );
}

describe("the web's kept share links", () => {
  it("keeps a workspace's link for a later page load, and forgets it when told to", async () => {
    const storage = memoryStorage();

    await sharingOver(storage).saveLink(WORKSPACE, LINK);

    const later = sharingOver(storage);
    expect(await later.savedLink(WORKSPACE)).toEqual(LINK);
    expect(await later.savedLink(OTHER_WORKSPACE)).toBeNull();

    await later.saveLink(WORKSPACE, null);
    expect(await sharingOver(storage).savedLink(WORKSPACE)).toBeNull();
    expect(storage.values.size).toBe(0);
  });

  it("reads a kept copy that is not a link as none, and one that does not parse as unknown", async () => {
    const storage = memoryStorage();
    await sharingOver(storage).saveLink(WORKSPACE, LINK);
    const [key] = [...storage.values.keys()];

    for (const damaged of ["null", '{"service_labels":{}}']) {
      storage.values.set(key, damaged);
      expect(await sharingOver(storage).savedLink(WORKSPACE)).toBeNull();
    }
    storage.values.set(key, "{not json");
    expect(await sharingOver(storage).savedLink(WORKSPACE)).toBeUndefined();
  });

  it("keeps nothing, and cannot say what it keeps, without failing, in a browser that refuses its storage", async () => {
    const refusing: StorageLike = {
      getItem: () => {
        throw new DOMException("denied", "SecurityError");
      },
      setItem: () => {
        throw new DOMException("full", "QuotaExceededError");
      },
      removeItem: () => {
        throw new DOMException("denied", "SecurityError");
      },
    };
    const sharing = sharingOver(refusing);

    await expect(sharing.saveLink(WORKSPACE, LINK)).resolves.toBeUndefined();
    await expect(sharing.savedLink(WORKSPACE)).resolves.toBeUndefined();
  });
});
