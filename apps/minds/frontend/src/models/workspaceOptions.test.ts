import { afterEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "../platform/adapter";
import { platformOverJson, settle, withMachineSize } from "../testing";
import { WINDOW_LOGIN_LAPSED_SENTENCE } from "./errors";
import type { RequestResult, ResponseBody } from "./errors";
import {
  INVALID_HEX_SENTENCE,
  WorkspaceOptionsModel,
  formatPendingMachineSize,
  machineSizeChangeBody,
  machineSizeDraftError,
  resizableMachineSizeDimensions,
  normalizeWorkspaceColorHex,
} from "./workspaceOptions";
import type { WorkspaceMachineSizeData } from "./workspaceOptions";

afterEach(() => {
  vi.unstubAllGlobals();
});

const OWNER = "owner@example.com";

type FetchResult = RequestResult;

interface RecordedRequest {
  url: string;
  method: string;
  body: unknown;
}

function makeFetchStub(
  responder: (url: string, init?: RequestInit) => RequestResult,
): {
  requests: RecordedRequest[];
  fetchJson: (
    url: string,
    init?: RequestInit,
  ) => Promise<ReturnType<typeof responder>>;
} {
  const requests: RecordedRequest[] = [];
  return {
    requests,
    fetchJson: (url: string, init?: RequestInit) => {
      requests.push({
        url,
        method: init?.method ?? "GET",
        body:
          typeof init?.body === "string"
            ? (JSON.parse(init.body) as unknown)
            : null,
      });
      return Promise.resolve(responder(url, init));
    },
  };
}

describe("WorkspaceOptionsModel", () => {
  it("loads options data and reports load failures", async () => {
    const stub = makeFetchStub((url) => {
      if (url.includes("/ui/api/workspaces/")) {
        return {
          ok: true,
          status: 200,
          body: {
            agent_id: "agent-" + "b".repeat(32),
            host_id: "host-" + "b".repeat(32),
            name: "sunny",
            color: "#0b292b",
            palette: { confusion: "#0b292b" },
            is_stale: false,
            is_provider_signed_out: false,
            is_account_owned_provider: false,
            leased_owner_email: "",
            has_account: true,
            account_email: OWNER,
            account_display_name: "Owner Person",
            account_profile_picture_url: "https://pictures.example/owner.png",
            current_account: {
              user_id: "u1",
              email: OWNER,
              display_name: null,
            },
            accounts: [],
            app_services: [],
            service_labels: {},
            whole_service: "system_interface",
            public_email_domains: ["gmail.com"],
            grantable_email_domain: "example.com",
          },
        };
      }
      return {
        ok: true,
        status: 200,
        body: {
          enabled: false,
          url: null,
          grants: {
            workspace: { emails: [], email_domains: [] },
            services: {},
          },
        },
      };
    });
    const model = new WorkspaceOptionsModel("agent-" + "b".repeat(32), {
      platform: platformOverJson(stub.fetchJson),
      redraw: () => undefined,
      shareOverrides: {
        setTimer: () => 0,
        clearTimer: () => undefined,
        monotonicNowMs: () => 0,
      },
    });

    await model.load();

    expect(model.status).toBe("ready");
    expect(model.data?.name).toBe("sunny");
    expect(model.share).not.toBeNull();
    expect(model.share?.granterEmail).toBe(OWNER);
    expect(model.share?.wholeService).toBe("system_interface");
  });

  it("asks Imbue Cloud about the workspace's share as the account it is shared from, by its host", async () => {
    const agentId = "agent-" + "b".repeat(32);
    const hostId = "host-" + "b".repeat(32);
    const stub = makeFetchStub((url) => {
      if (url.includes("/ui/api/workspaces/"))
        return {
          ok: true,
          status: 200,
          body: {
            agent_id: agentId,
            host_id: hostId,
            name: "sunny",
            workspace_name: "Sunny",
            current_account: { user_id: "u1", email: OWNER, display_name: null },
            account_email: OWNER,
            accounts: [],
            app_services: [],
            service_labels: {},
            whole_service: "system_interface",
            public_email_domains: [],
          },
        };
      if (url.endsWith("/invitation-outcomes"))
        return { ok: true, status: 200, body: { host_id: hostId, outcomes: [] } };
      return {
        ok: true,
        status: 200,
        body: {
          enabled: true,
          url: "https://m.relay.example/",
          grants: { workspace: { emails: [], email_domains: [] }, services: {} },
        },
      };
    });
    const model = new WorkspaceOptionsModel(agentId, {
      platform: platformOverJson(stub.fetchJson),
      redraw: () => undefined,
      shareOverrides: {
        setTimer: () => 0,
        clearTimer: () => undefined,
        monotonicNowMs: () => 0,
      },
    });

    await model.load();
    await settle();
    await settle();

    expect(stub.requests.map((request) => request.url)).toContain(
      `/ui/api/passthrough/connector/u1/shares/${hostId}/invitation-outcomes`,
    );
  });

  it("never asks Imbue Cloud about a share under the workspace's own id when its machine is not known", async () => {
    const agentId = "agent-" + "b".repeat(32);
    const stub = makeFetchStub((url) => {
      if (url.includes("/ui/api/workspaces/"))
        return {
          ok: true,
          status: 200,
          body: {
            agent_id: agentId,
            host_id: "",
            name: "sunny",
            current_account: { user_id: "u1", email: OWNER, display_name: null },
            account_email: OWNER,
            accounts: [],
            app_services: [],
            service_labels: {},
            whole_service: "system_interface",
            public_email_domains: [],
          },
        };
      return {
        ok: true,
        status: 200,
        body: {
          enabled: true,
          url: "https://m.relay.example/",
          grants: { workspace: { emails: [], email_domains: [] }, services: {} },
        },
      };
    });
    const model = new WorkspaceOptionsModel(agentId, {
      platform: platformOverJson(stub.fetchJson),
      redraw: () => undefined,
      shareOverrides: {
        setTimer: () => 0,
        clearTimer: () => undefined,
        monotonicNowMs: () => 0,
      },
    });

    await model.load();
    await settle();
    await settle();

    // The share's document was read, so what it says is what the panel acts on.
    expect(stub.requests.map((request) => request.url)).toContain(
      `/api/v1/workspace-sharing/${agentId}`,
    );
    expect(
      stub.requests.filter((request) => request.url.includes("/ui/api/passthrough/connector/")),
    ).toEqual([]);
  });

  it("tells a load the window's login lapsed on apart from one that failed", async () => {
    const answers = [
      { ok: false, status: 401, body: { error: "Not authenticated" } },
      { ok: false, status: 404, body: { error: "Unknown workspace" } },
      {
        ok: false,
        status: 0,
        body: { error: "Could not reach the app server." },
      },
    ];
    const stub = makeFetchStub(() => answers.shift() as FetchResult);
    const model = new WorkspaceOptionsModel("agent-" + "d".repeat(32), {
      platform: platformOverJson(stub.fetchJson),
      redraw: () => undefined,
    });

    await model.load();
    expect(model.isLoadReconnectNeeded).toBe(true);
    expect(model.loadError?.message).toBe(
      "Imbue Studio needs to restart to reconnect this window.",
    );
    expect(model.isLoadErrorReportable).toBe(false);

    await model.load();
    expect(model.isLoadReconnectNeeded).toBe(false);
    expect(model.loadError?.message).toBe(
      "Couldn't load this workspace's settings. Try again. If this persists, report a bug.",
    );
    expect(model.loadError?.details).toContain("Unknown workspace");
    expect(model.isLoadErrorReportable).toBe(true);

    // The sentence already says to try again in a moment: no report asked for.
    await model.load();
    expect(model.loadError?.message).toBe(
      "Imbue Studio didn't respond. Try again in a moment.",
    );
    expect(model.isLoadErrorReportable).toBe(false);
  });

  it("rename names a fixable refusal plainly and keeps a failure's output behind the details", async () => {
    const answers = [
      {
        ok: false,
        status: 409,
        body: {
          error:
            "A workspace named 'new-name' already exists. Pick a different name.",
        },
      },
      {
        ok: false,
        status: 502,
        body: { error: "Failed to rename workspace host: mngr: boom" },
      },
    ];
    const stub = makeFetchStub(() => answers.shift() as FetchResult);
    const model = new WorkspaceOptionsModel("agent-" + "c".repeat(32), {
      platform: platformOverJson(stub.fetchJson),
      redraw: () => undefined,
    });

    expect(await model.rename("   ")).toBe(false);
    expect(model.renameRefusal).toContain("required");

    expect(await model.rename("new-name")).toBe(false);
    expect(model.renameRefusal).toBe(
      "A workspace named 'new-name' already exists. Pick a different name.",
    );
    expect(model.renameError).toBeNull();

    expect(await model.rename("new-name")).toBe(false);
    expect(model.renameRefusal).toBe("");
    expect(model.renameError?.message).toBe(
      "Couldn't rename this workspace. Try again. If this persists, report a bug.",
    );
    expect(model.renameError?.details).toContain("mngr: boom");
  });

  it("reverts a color pick to the saved color when the save is refused", async () => {
    const stub = makeFetchStub(() => ({
      ok: false,
      status: 422,
      body: { error: "invalid_hex" },
    }));
    const model = new WorkspaceOptionsModel("agent-" + "d".repeat(32), {
      platform: platformOverJson(stub.fetchJson),
      redraw: () => undefined,
    });
    model.lastSavedColor = "#0b292b";

    const saved = model.pickColor("#123456");
    expect(model.pendingColor).toBe("#123456");
    await saved;

    expect(model.pendingColor).toBeNull();
    expect(model.lastSavedColor).toBe("#0b292b");
    expect(model.colorRefusal).toBe(INVALID_HEX_SENTENCE);
    expect(model.colorError).toBeNull();
  });

  it("says in the refusal's own words that a workspace is too new to be recolored from this app", async () => {
    const sentence =
      "This workspace is on a newer version than this copy of Imbue Studio can work with. Update Imbue Studio, then try again.";
    const stub = makeFetchStub(() => ({
      ok: false,
      status: 409,
      body: { error: sentence, code: "NEWER_WORKSPACE", remedy: "UPDATE_APP" },
    }));
    const model = new WorkspaceOptionsModel("agent-" + "e".repeat(32), {
      platform: platformOverJson(stub.fetchJson),
      redraw: () => undefined,
    });

    await model.pickColor("#111111");

    expect(model.colorRefusal).toBe(sentence);
    expect(model.colorError).toBeNull();
  });

  it("names a coded color refusal plainly and gives any other failure the fallback with its details", async () => {
    const answers: FetchResult[] = [
      { ok: false, status: 502, body: { error: "host_unreachable" } },
      { ok: false, status: 500, body: { error: "mngr label: boom" } },
      { ok: false, status: 0, body: { error: "Failed to fetch" } },
    ];
    const stub = makeFetchStub(() => answers.shift() as FetchResult);
    const model = new WorkspaceOptionsModel("agent-" + "e".repeat(32), {
      platform: platformOverJson(stub.fetchJson),
      redraw: () => undefined,
    });

    await model.pickColor("#111111");
    expect(model.colorRefusal).toBe(
      "Could not reach the machine host. Try again in a moment.",
    );
    expect(model.colorError).toBeNull();

    await model.pickColor("#222222");
    expect(model.colorRefusal).toBe("");
    expect(model.colorError?.message).toBe(
      "Couldn't save this workspace's color. Try again. If this persists, report a bug.",
    );
    expect(model.colorError?.details).toContain("mngr label: boom");
    expect(model.isColorErrorReportable).toBe(true);

    await model.pickColor("#333333");
    expect(model.colorError?.message).toBe(
      "Imbue Studio didn't respond. Try again in a moment.",
    );
    expect(model.isColorErrorReportable).toBe(false);
  });

  it("says a color pick was refused for a workspace a newer version manages, and offers no bug report", async () => {
    const stub = makeFetchStub(() => ({
      ok: false,
      status: 409,
      body: { error: "record_too_new" },
    }));
    const model = new WorkspaceOptionsModel("agent-" + "e".repeat(32), {
      platform: platformOverJson(stub.fetchJson),
      redraw: () => undefined,
    });

    await model.pickColor("#111111");

    expect(model.colorRefusal).toBe(
      "This workspace was set up by a newer version of Imbue Studio. *Update Imbue Studio to change its color.*",
    );
    expect(model.colorError).toBeNull();
  });

  it("shows the route's own sentence for a refused account link, and the restart sentence for a lapsed login", async () => {
    const answers: FetchResult[] = [
      {
        ok: false,
        status: 409,
        body: { error: "This workspace is already linked to another account." },
      },
      { ok: false, status: 401, body: { error: "Unauthorized" } },
      { ok: false, status: 500, body: null },
    ];
    const stub = makeFetchStub(() => answers.shift() as FetchResult);
    const model = new WorkspaceOptionsModel("agent-" + "f".repeat(32), {
      platform: platformOverJson(stub.fetchJson),
      redraw: () => undefined,
    });

    expect(await model.setAccount("account-1")).toBe(false);
    expect(model.accountError?.message).toBe(
      "This workspace is already linked to another account.",
    );
    expect(model.isAccountReconnectNeeded).toBe(false);
    expect(model.isAccountErrorReportable).toBe(true);

    expect(await model.setAccount(null)).toBe(false);
    expect(model.accountError?.message).toBe(
      "Imbue Studio needs to restart to reconnect this window.",
    );
    expect(model.isAccountReconnectNeeded).toBe(true);
    expect(model.isAccountErrorReportable).toBe(false);

    expect(await model.setAccount(null)).toBe(false);
    expect(model.accountError?.message).toBe(
      "Couldn't unlink this workspace from its account. Try again. If this persists, report a bug.",
    );
    expect(model.isAccountReconnectNeeded).toBe(false);
  });

  describe("color picks during a slow save", () => {
    type Reply = RequestResult;

    function makeHeldColorModel(): {
      model: WorkspaceOptionsModel;
      sentColors: string[];
      reply: (response: Reply) => Promise<void>;
    } {
      const sentColors: string[] = [];
      const heldReplies: ((response: Reply) => void)[] = [];
      const model = new WorkspaceOptionsModel("agent-" + "f".repeat(32), {
        platform: platformOverJson((_url, init) => {
          sentColors.push(
            (JSON.parse(String(init?.body)) as { color: string }).color,
          );
          return new Promise((resolve) => heldReplies.push(resolve));
        }),
        redraw: () => undefined,
      });
      model.lastSavedColor = "#0b292b";
      const reply = async (response: Reply): Promise<void> => {
        const resolveOldest = heldReplies.shift();
        if (resolveOldest === undefined) throw new Error("no save in flight");
        resolveOldest(response);
        await settle();
      };
      return { model, sentColors, reply };
    }

    it("sends every pick at once and settles on the latest pick's answer", async () => {
      const { model, sentColors, reply } = makeHeldColorModel();

      void model.pickColor("#111111");
      void model.pickColor("#222222");
      void model.pickColor("#333333");

      expect(sentColors).toEqual(["#111111", "#222222", "#333333"]);
      expect(model.pendingColor).toBe("#333333");

      await reply({ ok: true, status: 200, body: {} });
      await reply({ ok: true, status: 200, body: {} });
      expect(model.pendingColor).toBe("#333333");

      await reply({ ok: true, status: 200, body: {} });
      expect(model.lastSavedColor).toBe("#333333");
      expect(model.pendingColor).toBeNull();
      expect(model.colorRefusal).toBe("");
      expect(model.colorError).toBeNull();
    });

    it("does not report a superseded pick's failure", async () => {
      const { model, sentColors, reply } = makeHeldColorModel();

      void model.pickColor("#111111");
      void model.pickColor("#222222");
      await reply({
        ok: false,
        status: 502,
        body: { error: "host_unreachable" },
      });

      expect(sentColors).toEqual(["#111111", "#222222"]);
      expect(model.colorRefusal).toBe("");
      expect(model.colorError).toBeNull();
      expect(model.pendingColor).toBe("#222222");

      await reply({ ok: true, status: 200, body: {} });
      expect(model.lastSavedColor).toBe("#222222");
      expect(model.colorRefusal).toBe("");
      expect(model.colorError).toBeNull();
    });

    it("sends nothing when the pick is the already saved color", async () => {
      const { model, sentColors } = makeHeldColorModel();

      await model.pickColor("#0b292b");

      expect(sentColors).toEqual([]);
      expect(model.pendingColor).toBeNull();
      expect(model.lastSavedColor).toBe("#0b292b");
    });

    it("sends the saved color back when a pick returns to it while another is saving", async () => {
      const { model, sentColors, reply } = makeHeldColorModel();

      void model.pickColor("#111111");
      void model.pickColor("#0b292b");
      await reply({ ok: true, status: 200, body: {} });
      await reply({ ok: true, status: 200, body: {} });

      expect(sentColors).toEqual(["#111111", "#0b292b"]);
      expect(model.lastSavedColor).toBe("#0b292b");
      expect(model.pendingColor).toBeNull();
    });
  });
});

describe("Remove workspace refusals", () => {
  async function refusedDestroy(status: number, body: ResponseBody) {
    const model = new WorkspaceOptionsModel("agent-" + "e".repeat(32), {
      platform: platformOverJson(makeFetchStub(() => ({ ok: false, status, body })).fetchJson),
      redraw: () => undefined,
    });
    expect(await model.destroy()).toBe(false);
    expect(model.isDestroyPending).toBe(false);
    return model.destroyFailure!;
  }

  it("words each refusal by the route's code, with its own text behind See details", async () => {
    const unresolved = await refusedDestroy(409, {
      error: "Cannot resolve a host to destroy for agent-x",
      code: "WORKSPACE_MACHINE_UNRESOLVED",
    });
    expect(unresolved.error.message).toBe(
      "Imbue Studio can't tell which machine this workspace is running on, so it can't remove it yet. " +
        "Try again in a minute. If this persists, report a bug.",
    );
    expect(unresolved.error.details).toContain(
      "HTTP 409\nCannot resolve a host to destroy for agent-x",
    );

    const unknown = await refusedDestroy(404, {
      error: "Unknown workspace agent-x",
      code: "WORKSPACE_UNKNOWN",
    });
    expect(unknown.error.message).toContain(
      "Imbue Studio can't find this workspace any more.",
    );
    expect(unknown.isBugReportOffered).toBe(false);
    expect(unknown.remedy).toBe("back-to-workspaces");

    const unconfigured = await refusedDestroy(501, {
      error: "Workspace management not configured",
      code: "WORKSPACE_MANAGEMENT_UNCONFIGURED",
    });
    expect(unconfigured.remedy).toBe("RESTART_APP");

    const tooNew = await refusedDestroy(409, {
      error: "managed by a newer version",
      code: "RECORD_TOO_NEW",
    });
    expect(tooNew.error.message).toBe(
      "This workspace was set up by a newer version of Imbue Studio. *Update Imbue Studio to remove it.*",
    );
    expect(tooNew.remedy).toBe("UPDATE_APP");
  });

  it("falls back to our sentence for an unexplained refusal, and says when nothing answered", async () => {
    const crashed = await refusedDestroy(500, null);
    expect(crashed.error).toEqual({
      message:
        "Couldn't start removing this workspace. Try again. If this persists, report a bug.",
      details: "HTTP 500",
    });
    expect(crashed.isBugReportOffered).toBe(true);

    const unanswered = await refusedDestroy(0, null);
    expect(unanswered.error.message).toBe(
      "Imbue Studio didn't respond. Try again in a moment.",
    );
  });

  it("offers a restart, not a retry, when the window's own login lapsed", async () => {
    const lapsed = await refusedDestroy(401, { error: "Not authenticated" });
    expect(lapsed.error.message).toBe(WINDOW_LOGIN_LAPSED_SENTENCE);
    expect(lapsed.error.details).toContain("Not authenticated");
    expect(lapsed.isBugReportOffered).toBe(false);
    expect(lapsed.remedy).toBe("RESTART_APP");
  });
});

describe("pure helpers", () => {
  it("normalizes short and long hex forms and rejects garbage", () => {
    expect(normalizeWorkspaceColorHex(" #ABC ")).toBe("#aabbcc");
    expect(normalizeWorkspaceColorHex("abc")).toBe("#aabbcc");
    expect(normalizeWorkspaceColorHex("#a1b2c3")).toBe("#a1b2c3");
    expect(normalizeWorkspaceColorHex("a1b2c3")).toBe("#a1b2c3");
    expect(normalizeWorkspaceColorHex("#a1b2c3ff")).toBeNull();
    expect(normalizeWorkspaceColorHex("nope")).toBeNull();
  });
});

describe("machine size pending change and resize body", () => {
  const baseSize: WorkspaceMachineSizeData = {
    is_available: true,
    cpu_count: 4,
    memory_gb: 8,
    disk_gb: 28,
    is_resizable: false,
    is_disk_resizable: false,
    target_memory_gb: null,
    target_disk_gb: null,
    is_restart_needed_to_apply: false,
  };

  it("renders nothing pending when no restart is needed", () => {
    expect(formatPendingMachineSize(baseSize)).toBe("");
  });

  it("falls back to the current value for the factor without a pending target", () => {
    const pending = {
      ...baseSize,
      target_memory_gb: 16,
      is_restart_needed_to_apply: true,
    };
    expect(formatPendingMachineSize(pending)).toBe("16 GB RAM · 28 GB disk");
  });

  it("asks only for the dimensions that changed, and only those the machine can change", () => {
    const docker = { ...baseSize, is_resizable: true, disk_gb: null };
    expect(
      machineSizeChangeBody(docker, {
        cpu_count: "4",
        memory_gb: "16",
        disk_gb: "",
      }),
    ).toEqual({
      memory_gb: 16,
    });
    // The disk is typed but a docker machine has none to grow.
    expect(
      machineSizeChangeBody(docker, {
        cpu_count: "4",
        memory_gb: "8",
        disk_gb: "200",
      }),
    ).toBeNull();
    const lima = { ...baseSize, is_resizable: true, is_disk_resizable: true };
    expect(
      machineSizeChangeBody(lima, {
        cpu_count: "6",
        memory_gb: "8",
        disk_gb: "200",
      }),
    ).toEqual({
      cpu_count: 6,
      disk_gb: 200,
    });
  });

  it("refuses a resize that is not whole numbers of at least 1", () => {
    const lima = { ...baseSize, is_resizable: true, is_disk_resizable: true };
    expect(
      machineSizeChangeBody(lima, {
        cpu_count: "0",
        memory_gb: "8",
        disk_gb: "28",
      }),
    ).toBeNull();
    expect(
      machineSizeChangeBody(lima, {
        cpu_count: "4",
        memory_gb: "8.5",
        disk_gb: "28",
      }),
    ).toBeNull();
    expect(
      machineSizeChangeBody(lima, {
        cpu_count: "four",
        memory_gb: "8",
        disk_gb: "28",
      }),
    ).toBeNull();
  });
});

describe("WorkspaceOptionsModel machine size load", () => {
  it("stores an available size, and says why an unavailable one is missing", async () => {
    const availableModel = new WorkspaceOptionsModel("agent-1", {
      platform: platformOverJson(async () => ({
        ok: true,
        status: 200,
        body: {
          is_available: true,
          cpu_count: 4,
          memory_gb: 16,
          disk_gb: 56,
          is_resizable: true,
          is_disk_resizable: false,
          target_memory_gb: null,
          target_disk_gb: null,
          is_restart_needed_to_apply: false,
        },
      })),
      redraw: () => undefined,
    });
    expect(availableModel.machineSizeState).toBe("loading");
    await availableModel.loadMachineSize();
    expect(availableModel.machineSize?.memory_gb).toBe(16);
    expect(availableModel.machineSizeState).toBe("ready");
    expect(availableModel.isResizeOfferLoading).toBe(false);

    const unavailableModel = new WorkspaceOptionsModel("agent-2", {
      platform: platformOverJson(async () => ({
        ok: true,
        status: 200,
        body: { is_available: false },
      })),
      redraw: () => undefined,
    });
    await unavailableModel.loadMachineSize();
    expect(unavailableModel.machineSize).toBe(null);
    expect(unavailableModel.machineSizeState).toBe("unavailable");

    // A read that fails outright is told apart from a machine that reports no size.
    const unreadModel = new WorkspaceOptionsModel("agent-3", {
      platform: platformOverJson(async () => ({
        ok: false,
        status: 0,
        body: { error: "Could not reach the app server." },
      })),
      redraw: () => undefined,
    });
    await unreadModel.loadMachineSize();
    expect(unreadModel.machineSize).toBe(null);
    expect(unreadModel.machineSizeState).toBe("load_failed");

    // So is a size the server answers it could not read (the connector did
    // not answer for an Imbue Cloud machine, which always has one).
    const unreadByServerModel = new WorkspaceOptionsModel("agent-4", {
      platform: platformOverJson(async () => ({
        ok: true,
        status: 200,
        body: { is_available: false, is_read_failed: true },
      })),
      redraw: () => undefined,
    });
    await unreadByServerModel.loadMachineSize();
    expect(unreadByServerModel.machineSize).toBe(null);
    expect(unreadByServerModel.machineSizeState).toBe("load_failed");
  });

  const sizeOnly: WorkspaceMachineSizeData = {
    is_available: true,
    cpu_count: null,
    memory_gb: 8,
    disk_gb: 28,
    is_resizable: false,
    is_disk_resizable: false,
    target_memory_gb: null,
    target_disk_gb: null,
    is_restart_needed_to_apply: false,
    is_running: true,
    is_resize_offer_pending: true,
  };

  /** A platform whose reads of the machine's size `machineSize` answers. */
  function platformReadingSize(
    machineSize: (
      isResizeOfferIncluded: boolean,
    ) => FetchResult | Promise<FetchResult>,
  ): PlatformAdapter {
    return withMachineSize(
      platformOverJson(async () => ({ ok: true, status: 200, body: {} })),
      machineSize,
    );
  }

  it("reads the size first, then the offer the first read left pending", async () => {
    const offered: WorkspaceMachineSizeData = {
      ...sizeOnly,
      is_resize_offer_pending: false,
      is_resizable: true,
      is_disk_resizable: true,
      memory_choices_gb: [8, 16],
    };
    const seen: Array<{ isOfferIncluded: boolean; offerLoading: boolean }> = [];
    const model = new WorkspaceOptionsModel("agent-1", {
      platform: platformReadingSize((isOfferIncluded) => {
        seen.push({
          isOfferIncluded,
          offerLoading: model.isResizeOfferLoading,
        });
        return {
          ok: true,
          status: 200,
          body: isOfferIncluded ? offered : sizeOnly,
        };
      }),
      redraw: () => undefined,
    });

    await model.loadMachineSize();

    expect(seen.map((entry) => entry.isOfferIncluded)).toEqual([false, true]);
    // The size is held, and the controls read as loading, while the offer is read.
    expect(seen[1]?.offerLoading).toBe(true);
    expect(model.isResizeOfferLoading).toBe(false);
    expect(model.machineSize?.is_resizable).toBe(true);
    expect(model.machineSize?.memory_choices_gb).toEqual([8, 16]);
  });

  it("keeps the size read-only when the offer cannot be read", async () => {
    const model = new WorkspaceOptionsModel("agent-1", {
      platform: platformReadingSize((isOfferIncluded) =>
        isOfferIncluded
          ? { ok: false, status: 502, body: { error: "connector down" } }
          : { ok: true, status: 200, body: sizeOnly },
      ),
      redraw: () => undefined,
    });

    await model.loadMachineSize();

    expect(model.machineSizeState).toBe("ready");
    expect(model.isResizeOfferLoading).toBe(false);
    expect(model.machineSize?.memory_gb).toBe(8);
    expect(model.machineSize?.is_resizable).toBe(false);
    expect(model.machineSize?.is_resize_offer_pending).toBe(false);
  });

  it("drops a superseded read's offer, and its loading state, when the newer read fails", async () => {
    const offered: WorkspaceMachineSizeData = {
      ...sizeOnly,
      is_resize_offer_pending: false,
      is_resizable: true,
    };
    let answerOffer: () => void = () => undefined;
    let isSizeReadFailing = false;
    const model = new WorkspaceOptionsModel("agent-1", {
      platform: platformReadingSize((isOfferIncluded) =>
        new Promise((resolve) => {
          if (isOfferIncluded) {
            answerOffer = () =>
              resolve({ ok: true, status: 200, body: offered });
          } else {
            resolve(
              isSizeReadFailing
                ? { ok: false, status: 502, body: { error: "connector down" } }
                : { ok: true, status: 200, body: sizeOnly },
            );
          }
        })),
      redraw: () => undefined,
    });

    // The first read holds the size and is reading the offer when a second
    // read starts (as a reload of the page's data does) and fails outright.
    const first = model.loadMachineSize();
    await settle();
    expect(model.isResizeOfferLoading).toBe(true);
    isSizeReadFailing = true;
    await model.loadMachineSize();
    expect(model.isResizeOfferLoading).toBe(false);

    answerOffer();
    await first;

    expect(model.isResizeOfferLoading).toBe(false);
    // The size the first read held stays, read-only: its offer fetch was
    // abandoned, so nothing is checking the offer any more.
    expect(model.machineSize?.memory_gb).toBe(8);
    expect(model.machineSize?.is_resizable).toBe(false);
    expect(model.machineSize?.is_resize_offer_pending).toBe(false);
    expect(model.machineSizeState).toBe("ready");
  });
});

/** A model holding `size` (none while it is still to be read), whose requests
 * are recorded and answered by `respond`, and whose re-reads of a restarting
 * machine are collected in `scheduled` for the test to fire, rather than timed.
 * `readSize`, when given, answers the reads of the machine's size in place of
 * `respond`, and is told which of the two a read is. */
function machineSizeModel(
  size: WorkspaceMachineSizeData | null,
  respond: (
    url: string,
    init?: RequestInit,
  ) => FetchResult | Promise<FetchResult>,
  readSize?: (isResizeOfferIncluded: boolean) => FetchResult,
): {
  model: WorkspaceOptionsModel;
  requests: Array<{ url: string; body: unknown }>;
  scheduled: Array<() => void>;
  cancelledRefreshCount: () => number;
} {
  const requests: Array<{ url: string; body: unknown }> = [];
  const scheduled: Array<() => void> = [];
  let cancelledRefreshCount = 0;
  const backend = platformOverJson(async (url, init) => {
    requests.push({
      url,
      body: init?.body === undefined ? null : JSON.parse(String(init.body)),
    });
    return respond(url, init);
  });
  const model = new WorkspaceOptionsModel("agent-1", {
    platform:
      readSize === undefined ? backend : withMachineSize(backend, readSize),
    redraw: () => undefined,
    scheduleRefresh: (refresh) => {
      scheduled.push(refresh);
      return () => {
        cancelledRefreshCount += 1;
      };
    },
  });
  if (size !== null) model.machineSize = size;
  return {
    model,
    requests,
    scheduled,
    cancelledRefreshCount: () => cancelledRefreshCount,
  };
}

describe("WorkspaceOptionsModel machine resize", () => {
  const resizable: WorkspaceMachineSizeData = {
    is_available: true,
    cpu_count: 4,
    memory_gb: 8,
    disk_gb: null,
    is_resizable: true,
    is_disk_resizable: false,
    target_memory_gb: null,
    target_disk_gb: null,
    is_restart_needed_to_apply: false,
  };

  it("posts the changed dimensions, reports the restart, and re-reads the size", async () => {
    const { model, requests } = machineSizeModel(resizable, (url) =>
      url.endsWith("/machine-size") && url.startsWith("/api/v1/")
        ? {
            ok: true,
            status: 200,
            body: { is_restart_dispatched: true, operation_id: "agent-1" },
          }
        : { ok: true, status: 200, body: { ...resizable, memory_gb: 16 } },
    );

    const isRecorded = await model.resizeMachine({
      cpu_count: "4",
      memory_gb: "16",
      disk_gb: "",
    });

    expect(isRecorded).toBe(true);
    expect(requests[0]).toEqual({
      url: "/api/v1/workspaces/agent-1/machine-size",
      body: { memory_gb: 16 },
    });
    expect(requests[1]?.url).toBe("/ui/api/workspaces/agent-1/machine-size");
    // The restart is the section's one status, not a second notice.
    expect(model.resizeNotice).toBe("");
    expect(model.isRestartDispatched).toBe(true);
    expect(model.isRestartInProgress).toBe(true);
    expect(model.machineSize?.memory_gb).toBe(16);
    expect(model.resizeError).toBeNull();
    expect(model.resizeRefusal).toBe("");
  });

  it("says the size waits for the next start when the machine was stopped", async () => {
    const { model } = machineSizeModel(resizable, (url) =>
      url.startsWith("/api/v1/")
        ? {
            ok: true,
            status: 200,
            body: { is_restart_dispatched: false, operation_id: null },
          }
        : { ok: true, status: 200, body: resizable },
    );

    await model.resizeMachine({ cpu_count: "2", memory_gb: "8", disk_gb: "" });

    expect(model.resizeNotice).toContain("next starts");
  });

  it("sends nothing for an unchanged or invalid size, and says which", async () => {
    const { model, requests } = machineSizeModel(resizable, () => ({
      ok: true,
      status: 200,
      body: {},
    }));

    expect(
      await model.resizeMachine({
        cpu_count: "4",
        memory_gb: "8",
        disk_gb: "",
      }),
    ).toBe(false);
    expect(model.resizeRefusal).toBe("That's already this machine's size.");

    expect(
      await model.resizeMachine({
        cpu_count: "0",
        memory_gb: "8",
        disk_gb: "",
      }),
    ).toBe(false);
    expect(model.resizeRefusal).toContain("whole numbers");

    // A draft with every field cleared asks for a size; it is not the current one.
    expect(
      await model.resizeMachine({ cpu_count: "", memory_gb: "", disk_gb: "" }),
    ).toBe(false);
    expect(model.resizeRefusal).toContain("whole numbers");
    expect(requests).toEqual([]);
  });

  it("keeps the provider's refusal behind the details and another operation's sentence as it is", async () => {
    const answers = [
      {
        ok: false,
        status: 502,
        body: {
          error: "This machine couldn't be resized to that size.",
          reason: "SIZE_REFUSED",
          detail: "ERROR: docker has only 4 CPUs",
        },
      },
      {
        ok: false,
        status: 409,
        body: {
          error:
            "A restore is already in progress for this workspace. Wait for it to finish before starting another operation.",
          reason: "OPERATION_IN_PROGRESS",
        },
      },
      {
        ok: false,
        status: 503,
        body: { error: "Could not start the recovery worker" },
      },
    ];
    const { model } = machineSizeModel(
      resizable,
      () => answers.shift() as FetchResult,
    );
    const draft = { cpu_count: "64", memory_gb: "8", disk_gb: "" };

    expect(await model.resizeMachine(draft)).toBe(false);
    expect(model.resizeError?.message).toBe(
      "This machine couldn't be resized to that size.",
    );
    expect(model.resizeError?.details).toContain("docker has only 4 CPUs");

    expect(await model.resizeMachine(draft)).toBe(false);
    expect(model.resizeError).toBeNull();
    expect(model.resizeRefusal).toContain("A restore is already in progress");

    expect(await model.resizeMachine(draft)).toBe(false);
    expect(model.resizeError?.message).toBe(
      "Couldn't resize this machine. Try again. If this persists, report a bug.",
    );
  });
});

describe("an Imbue Cloud machine sized from the plan's choices", () => {
  const cloud: WorkspaceMachineSizeData = {
    is_available: true,
    cpu_count: null,
    memory_gb: 8,
    disk_gb: 28,
    is_resizable: true,
    is_disk_resizable: true,
    target_memory_gb: null,
    target_disk_gb: null,
    is_restart_needed_to_apply: false,
    is_running: true,
    is_transitioning: false,
    memory_choices_gb: [8, 16, 24, 32],
    is_memory_capped_by_plan: true,
    plan_memory_limit_gb: 40,
    other_machines_memory_gb: 8,
    max_disk_gb: 200,
    plan_disk_limit_gb: 280,
    other_machines_disk_gb: 28,
  };
  /** The machine with 16 GB of RAM saved, waiting for the restart that applies it. */
  const pendingCloud: WorkspaceMachineSizeData = {
    ...cloud,
    target_memory_gb: 16,
    is_restart_needed_to_apply: true,
  };
  /** The pending size as read while the app restarts the machine to apply it. */
  const restartingCloud: WorkspaceMachineSizeData = {
    ...pendingCloud,
    is_restart_in_progress: true,
  };
  /** The restarting machine's size alone, its offer left to the second read. */
  const restartingSizeOnly: WorkspaceMachineSizeData = {
    ...restartingCloud,
    is_resizable: false,
    is_disk_resizable: false,
    memory_choices_gb: [],
    is_resize_offer_pending: true,
  };

  it("offers RAM and disk but no CPUs, and asks only for what changed", () => {
    expect(resizableMachineSizeDimensions(cloud)).toEqual([
      "memory_gb",
      "disk_gb",
    ]);
    expect(
      machineSizeChangeBody(cloud, {
        cpu_count: "4",
        memory_gb: "16",
        disk_gb: "28",
      }),
    ).toEqual({
      memory_gb: 16,
    });
    expect(
      machineSizeChangeBody(cloud, {
        cpu_count: "",
        memory_gb: "8",
        disk_gb: "56",
      }),
    ).toEqual({
      disk_gb: 56,
    });
    expect(
      machineSizeChangeBody(cloud, {
        cpu_count: "",
        memory_gb: "8",
        disk_gb: "28",
      }),
    ).toBeNull();
  });

  it("refuses a RAM size off the plan's list and a disk outside its grow-only range", () => {
    expect(
      machineSizeDraftError(cloud, {
        cpu_count: "",
        memory_gb: "16",
        disk_gb: "56",
      }),
    ).toBeNull();
    expect(
      machineSizeDraftError(cloud, {
        cpu_count: "",
        memory_gb: "40",
        disk_gb: "28",
      }),
    ).toContain("up to 32 GB");
    expect(
      machineSizeDraftError(cloud, {
        cpu_count: "",
        memory_gb: "8",
        disk_gb: "20",
      }),
    ).toContain("at least 28 GB");
    expect(
      machineSizeDraftError(cloud, {
        cpu_count: "",
        memory_gb: "8",
        disk_gb: "201",
      }),
    ).toContain("up to 200 GB");
    // A machine sized by free numbers leaves the judging to its provider.
    const docker = {
      ...cloud,
      memory_choices_gb: [],
      is_disk_resizable: false,
    };
    expect(
      machineSizeDraftError(docker, {
        cpu_count: "64",
        memory_gb: "1000",
        disk_gb: "",
      }),
    ).toBeNull();
  });

  it("saves the size for the next restart and re-reads what was recorded", async () => {
    const { model, requests } = machineSizeModel(cloud, (url) =>
      url.startsWith("/api/v1/")
        ? {
            ok: true,
            status: 200,
            body: { is_restart_dispatched: false, operation_id: null },
          }
        : { ok: true, status: 200, body: pendingCloud },
    );

    expect(
      await model.resizeMachine({
        cpu_count: "",
        memory_gb: "16",
        disk_gb: "28",
      }),
    ).toBe(true);

    expect(requests[0]).toEqual({
      url: "/api/v1/workspaces/agent-1/machine-size",
      body: { memory_gb: 16 },
    });
    // The pending size the re-read carries is what says a restart applies it.
    expect(model.resizeNotice).toBe("");
    expect(model.isRestartDispatched).toBe(false);
    expect(model.machineSize?.target_memory_gb).toBe(16);
  });

  it("leaves a stopped machine's saved size to the pending notice too", async () => {
    const stopped = { ...cloud, is_running: false };
    const { model } = machineSizeModel(stopped, (url) =>
      url.startsWith("/api/v1/")
        ? {
            ok: true,
            status: 200,
            body: { is_restart_dispatched: false, operation_id: null },
          }
        : { ok: true, status: 200, body: stopped },
    );

    expect(
      await model.resizeMachine({
        cpu_count: "",
        memory_gb: "16",
        disk_gb: "28",
      }),
    ).toBe(true);

    expect(model.resizeNotice).toBe("");
  });

  it("says a picked size the machine already has is its size, without sending anything", async () => {
    const { model, requests } = machineSizeModel(cloud, () => ({
      ok: true,
      status: 200,
      body: {},
    }));

    expect(
      await model.resizeMachine({
        cpu_count: "",
        memory_gb: "8",
        disk_gb: "28",
      }),
    ).toBe(false);

    expect(requests).toEqual([]);
    expect(model.resizeRefusal).toBe("That's already this machine's size.");
  });

  it("explains a size off the list without sending anything", async () => {
    const { model, requests } = machineSizeModel(cloud, () => ({
      ok: true,
      status: 200,
      body: {},
    }));

    expect(
      await model.resizeMachine({
        cpu_count: "",
        memory_gb: "40",
        disk_gb: "28",
      }),
    ).toBe(false);

    expect(requests).toEqual([]);
    expect(model.resizeRefusal).toContain("up to 32 GB");
  });

  it("says the plan has no room for a size its quota refused, with the quota behind the details and no bug report", async () => {
    const { model } = machineSizeModel(cloud, () => ({
      ok: false,
      status: 409,
      body: {
        error: "Your plan cannot hold this size right now.",
        reason: "PLAN_LIMIT",
        detail: "active machine units limit is 16",
      },
    }));

    expect(
      await model.resizeMachine({
        cpu_count: "",
        memory_gb: "32",
        disk_gb: "28",
      }),
    ).toBe(false);
    expect(model.resizeError?.message).toBe(
      "Your plan doesn't have room for this size right now. Pick a smaller size.",
    );
    expect(model.resizeError?.details).toContain(
      "active machine units limit is 16",
    );
    expect(model.isResizeErrorReportable).toBe(false);
    expect(model.isResizeAccountLinkNeeded).toBe(false);
  });

  it("asks for the account link a resize was refused for, and lets a later refusal ask for a bug report again", async () => {
    let body: ResponseBody = {
      error: "This workspace is not linked to a signed-in Imbue Cloud account.",
      reason: "NOT_LINKED",
    };
    const { model } = machineSizeModel(cloud, () => ({
      ok: false,
      status: 409,
      body,
    }));
    const draft = { cpu_count: "", memory_gb: "32", disk_gb: "28" };

    await model.resizeMachine(draft);
    expect(model.resizeError?.message).toBe(
      "Link this workspace to your Imbue Cloud account before resizing its machine.",
    );
    expect(model.isResizeAccountLinkNeeded).toBe(true);
    expect(model.isResizeErrorReportable).toBe(false);

    body = { error: "Internal Server Error" };
    await model.resizeMachine(draft);
    expect(model.resizeError?.message).toBe(
      "Couldn't resize this machine. Try again. If this persists, report a bug.",
    );
    expect(model.isResizeAccountLinkNeeded).toBe(false);
    expect(model.isResizeErrorReportable).toBe(true);
  });

  it("restarts the machine through the host restart, reports it, and re-reads the size", async () => {
    const stopping = { ...cloud, is_running: false, is_transitioning: true };
    const { model, requests } = machineSizeModel(cloud, (url) =>
      url.endsWith("/restart")
        ? { ok: true, status: 202, body: { operation_id: "agent-1" } }
        : { ok: true, status: 200, body: stopping },
    );

    expect(await model.restartMachineToApplySize()).toBe(true);

    expect(requests.map((request) => request.url)).toEqual([
      "/api/v1/workspaces/agent-1/restart",
      "/ui/api/workspaces/agent-1/machine-size",
    ]);
    expect(requests[0]?.body).toEqual({ scope: "host" });
    expect(model.resizeNotice).toBe("");
    expect(model.isRestartDispatched).toBe(true);
    expect(model.isRestartInProgress).toBe(true);
    expect(model.isRestartBusy).toBe(false);
    expect(model.machineSize?.is_transitioning).toBe(true);

    const refused = machineSizeModel(cloud, () => ({
      ok: false,
      status: 409,
      body: { error: "A backup restore is running." },
    }));
    expect(await refused.model.restartMachineToApplySize()).toBe(false);
    expect(refused.model.resizeRefusal).toBe("A backup restore is running.");
  });

  it("keeps the restart in progress, re-reading until the app reports it over", async () => {
    // The connector keeps the machine running with its size pending until the
    // stop lands, which is exactly what would offer the restart a second time;
    // the app's own report of the running recovery is what the page follows.
    let isAppRestarting = true;
    const { model, requests, scheduled } = machineSizeModel(
      pendingCloud,
      (url) =>
        url.endsWith("/restart")
          ? { ok: true, status: 202, body: { operation_id: "agent-1" } }
          : {
              ok: true,
              status: 200,
              body: {
                ...pendingCloud,
                is_restart_in_progress: isAppRestarting,
              },
            },
    );

    expect(await model.restartMachineToApplySize()).toBe(true);
    expect(model.isRestartInProgress).toBe(true);
    expect(scheduled).toHaveLength(1);

    // The scheduled re-read still finds the restart running: stays held, re-armed once.
    scheduled[0]?.();
    await settle();
    expect(model.isRestartInProgress).toBe(true);
    expect(scheduled).toHaveLength(2);

    // Once the app reports the recovery over, the page lets go of its own memory of the dispatch.
    isAppRestarting = false;
    scheduled[1]?.();
    await settle();
    expect(model.isRestartDispatched).toBe(false);
    expect(model.isRestartInProgress).toBe(false);
    expect(scheduled).toHaveLength(2);
    expect(
      requests.filter((request) => request.url.includes("/ui/api/")),
    ).toHaveLength(3);
  });

  it("keeps re-reading through a read that fails while the restart runs", async () => {
    let sizeResponse: FetchResult = {
      ok: false,
      status: 502,
      body: { error: "connector down" },
    };
    const { model, scheduled } = machineSizeModel(pendingCloud, (url) =>
      url.endsWith("/restart")
        ? { ok: true, status: 202, body: { operation_id: "agent-1" } }
        : sizeResponse,
    );

    // The re-read right after the dispatch fails: the page keeps what it knew
    // and the restart stays in progress, with the next re-read armed.
    expect(await model.restartMachineToApplySize()).toBe(true);
    expect(model.isRestartInProgress).toBe(true);
    expect(model.machineSize).toBe(pendingCloud);
    expect(scheduled).toHaveLength(1);

    scheduled[0]?.();
    await settle();
    expect(model.isRestartInProgress).toBe(true);
    expect(scheduled).toHaveLength(2);

    sizeResponse = {
      ok: true,
      status: 200,
      body: { ...pendingCloud, is_restart_in_progress: false },
    };
    scheduled[1]?.();
    await settle();
    expect(model.isRestartInProgress).toBe(false);
    expect(scheduled).toHaveLength(2);
  });

  it("lets go of a restart the app reports over even when the size cannot be shown", async () => {
    // The size was read mid-restart, so the held size reports the restart too.
    let isAppRestarting = true;
    const { model, scheduled } = machineSizeModel(restartingCloud, (url) =>
      url.endsWith("/restart")
        ? { ok: true, status: 202, body: { operation_id: "agent-1" } }
        : {
            ok: true,
            status: 200,
            body: {
              is_available: false,
              is_restart_in_progress: isAppRestarting,
            },
          },
    );

    // The connector has nothing to show for the machine while it restarts.
    expect(await model.restartMachineToApplySize()).toBe(true);
    expect(model.isRestartInProgress).toBe(true);
    expect(model.machineSize).toBe(restartingCloud);
    expect(scheduled).toHaveLength(1);

    // The app reports the restart over before the size can be shown again
    // (the account was signed out, say): the page stops following it rather
    // than re-reading for as long as it stays open.
    isAppRestarting = false;
    scheduled[0]?.();
    await settle();
    expect(model.isRestartDispatched).toBe(false);
    expect(model.machineSize?.is_restart_in_progress).toBe(false);
    expect(model.isRestartInProgress).toBe(false);
    expect(model.machineSize?.target_memory_gb).toBe(16);
    expect(scheduled).toHaveLength(1);
  });

  it("arms the re-read of a restarting machine only once its offer read has answered", async () => {
    let scheduledWhenOfferRead: number | null = null;
    const { model, scheduled } = machineSizeModel(
      null,
      () => ({ ok: true, status: 200, body: {} }),
      (isOfferIncluded) => {
        if (isOfferIncluded) {
          scheduledWhenOfferRead = scheduled.length;
          return { ok: true, status: 200, body: restartingCloud };
        }
        return { ok: true, status: 200, body: restartingSizeOnly };
      },
    );

    await model.loadMachineSize();

    // Had the re-read been armed between the two fetches, it could fire during
    // the slow offer read and supersede it, so the offer would never land.
    expect(scheduledWhenOfferRead).toBe(0);
    expect(scheduled).toHaveLength(1);
    expect(model.isRestartInProgress).toBe(true);
    expect(model.machineSize?.is_resizable).toBe(true);
  });

  it("lets go of a restart the offer read reports over when it cannot show the size", async () => {
    const { model, scheduled } = machineSizeModel(
      null,
      () => ({ ok: true, status: 200, body: {} }),
      (isOfferIncluded) =>
        isOfferIncluded
          ? {
              ok: true,
              status: 200,
              body: { is_available: false, is_restart_in_progress: false },
            }
          : { ok: true, status: 200, body: restartingSizeOnly },
    );

    await model.loadMachineSize();

    // The size read saw the restart running; the offer read, answered once it
    // was over, could not show the size any more but still reports that, so
    // the page is not left re-reading to find it out.
    expect(model.machineSize?.memory_gb).toBe(8);
    expect(model.machineSize?.is_resize_offer_pending).toBe(false);
    expect(model.machineSize?.is_restart_in_progress).toBe(false);
    expect(model.isRestartInProgress).toBe(false);
    expect(scheduled).toHaveLength(0);
  });

  it("stops following the restart once the page is left, even with a read in flight", async () => {
    let answerRead: () => void = () => undefined;
    const { model, scheduled, cancelledRefreshCount } = machineSizeModel(
      restartingCloud,
      (url) =>
        new Promise<FetchResult>((resolve) => {
          answerRead = () =>
            resolve(
              url.endsWith("/restart")
                ? { ok: true, status: 202, body: { operation_id: "agent-1" } }
                : { ok: true, status: 200, body: restartingCloud },
            );
        }),
    );

    // The dispatch is answered, then the re-read that follows it.
    const restarted = model.restartMachineToApplySize();
    answerRead();
    await settle();
    answerRead();
    expect(await restarted).toBe(true);
    expect(scheduled).toHaveLength(1);

    // The armed re-read fires and its fetch is still in flight when the page is left.
    scheduled[0]?.();
    await settle();
    model.dispose();
    answerRead();
    await settle();

    // The timer had already fired, so there was nothing to cancel; the answer
    // that lands on a left page arms no further re-read.
    expect(cancelledRefreshCount()).toBe(0);
    expect(scheduled).toHaveLength(1);
  });
});
