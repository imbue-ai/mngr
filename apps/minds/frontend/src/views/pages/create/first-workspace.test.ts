import { afterEach, describe, expect, it, vi } from "vitest";
import { createFormDefaults, createFormDefaultsWithMasterPassword, jsonResponse, recordingFetch } from "../../../testing";
import {
  areDefaultsStale,
  firstWorkspaceCreateBody,
  isFirstRunCreateAskingAboutBackups,
  readFirstWorkspaceDefaults,
} from "./first-workspace";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("firstWorkspaceCreateBody", () => {
  it("is the create form's remote preset under the flow's account, with its region", () => {
    const body = firstWorkspaceCreateBody(createFormDefaults(), "user-1");
    expect(body).toMatchObject({
      launch_mode: "IMBUE_CLOUD",
      backup_provider: "IMBUE_CLOUD",
      account_id: "user-1",
      region: "US-WEST-OR",
      git_url: "https://github.com/imbue-ai/default-workspace-template.git",
      branch: "minds-v9.9.9",
      color: "#0b292b",
      host_name: "",
    });
  });

  it("runs under the flow's account", () => {
    const withBob = createFormDefaults({
      account: {
        user_id: "user-2",
        email: "bob@example.com",
        state: "SIGNED_IN",
        is_connection_owner_eligible: true,
      },
    });
    expect(firstWorkspaceCreateBody(withBob, "user-2")).toMatchObject({
      account_id: "user-2",
    });
  });

  it("runs the first workspace on this computer when the defaults say the first run is local", () => {
    const body = firstWorkspaceCreateBody(createFormDefaults({ is_first_run_local: true, local_launch_mode: "LIMA" }), "user-1");
    expect(body).toMatchObject({ launch_mode: "LIMA" });
  });
});

describe("areDefaultsStale", () => {
  it("re-reads defaults that do not list the flow's account", () => {
    // The route reads the defaults when it mounts, which on a first run is
    // before the account step; a create built from those could not name the
    // account that signed in since.
    expect(
      areDefaultsStale(createFormDefaults({ account: null }), "user-1"),
    ).toBe(true);
    expect(areDefaultsStale(createFormDefaults(), "user-2")).toBe(true);
  });

  it("keeps defaults that already list the flow's account", () => {
    expect(areDefaultsStale(createFormDefaults(), "user-1")).toBe(false);
  });

  it("has nothing to keep when none were read", () => {
    expect(areDefaultsStale(null, "user-1")).toBe(true);
  });
});

describe("isFirstRunCreateAskingAboutBackups", () => {
  it("asks nothing of a first workspace on Imbue Cloud, the remote preset's", () => {
    expect(isFirstRunCreateAskingAboutBackups(createFormDefaultsWithMasterPassword(false, false), "user-1")).toBe(false);
  });

  it("asks an account with no master password about a first workspace on this computer with backups", () => {
    const local = createFormDefaultsWithMasterPassword(false, false, { is_first_run_local: true, local_launch_mode: "LIMA" });
    expect(isFirstRunCreateAskingAboutBackups(local, "user-1")).toBe(true);
  });
});

describe("readFirstWorkspaceDefaults", () => {
  /** The backend's form defaults, answered from `respond` by whether the read skips the local probes. */
  function serveDefaults(respond: (isLocalProbeSkipped: boolean) => object) {
    const backend = recordingFetch((url) =>
      Promise.resolve(jsonResponse(respond(new URL(url, "http://studio").searchParams.has("skip_local_probes")))),
    );
    vi.stubGlobal("fetch", backend.fetchImpl);
    return backend.requests;
  }

  it("keeps defaults already read under the account, and reads nothing", async () => {
    const requests = serveDefaults(() => ({}));
    const cached = createFormDefaults();

    expect(await readFirstWorkspaceDefaults("user-1", cached)).toBe(cached);
    expect(requests).toEqual([]);
  });

  it("reads the account's defaults without the local probes when none under it were read", async () => {
    const requests = serveDefaults(() => createFormDefaults());

    expect(await readFirstWorkspaceDefaults("user-1", createFormDefaults({ account: null }))).toMatchObject({
      account: { user_id: "user-1" },
    });
    expect(requests).toEqual(["/ui/api/create/form-defaults?account=user-1&skip_local_probes=1"]);
  });

  it("reads them again with the local probes when they say the first run is local", async () => {
    const requests = serveDefaults((isLocalProbeSkipped) =>
      createFormDefaults({ is_first_run_local: true, local_launch_mode: isLocalProbeSkipped ? "" : "LIMA" }),
    );

    expect((await readFirstWorkspaceDefaults("user-1", null)).local_launch_mode).toBe("LIMA");
    expect(requests).toEqual([
      "/ui/api/create/form-defaults?account=user-1&skip_local_probes=1",
      "/ui/api/create/form-defaults?account=user-1",
    ]);
  });

  it("rejects when the defaults cannot be read", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve(jsonResponse({ error: "down" }, 503)));

    await expect(readFirstWorkspaceDefaults("user-1", null)).rejects.toThrow();
  });
});
