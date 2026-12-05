// @vitest-environment jsdom
import m from "mithril";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearAppContextForTests,
  getAppContext,
  registerAppContext,
} from "../../../app-context";
import { createEmptyStores } from "../../../models/boot";
import {
  buttonLabelled,
  buttonLabels,
  InertEventSource,
  jsonResponse,
  mountInBody,
  primaryButtonLabels,
  settle,
  workspacesMessage,
} from "../../../testing";
import { BackupOperationController } from "../../../models/backups";
import { ShellState } from "../../shell/shell-state";
import { BackupGroup } from "./BackupGroup";

const AGENT_ID = "agent-11";

interface BackupRoutes {
  /** The service check's verdict; null for a check route that fails. */
  check: Record<string, unknown> | null;
  listing?: Record<string, unknown>;
  verificationStatus?: number;
  updateStatus?: number;
  /** What setting a master password is answered with; done when left out. */
  masterPasswordSet?: { status: number; body: Record<string, unknown> };
}

interface RecordedRequests {
  posts: string[];
  postBodies: unknown[];
  gets: string[];
}

function stubBackupRoutes(routes: BackupRoutes): RecordedRequests {
  const requests: RecordedRequests = { posts: [], postBodies: [], gets: [] };
  vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      requests.posts.push(url);
      requests.postBodies.push(
        typeof init.body === "string" ? JSON.parse(init.body) : null,
      );
      if (url.endsWith("/master-password/set")) {
        const answer = routes.masterPasswordSet ?? {
          status: 200,
          body: { state: "SET", removal_blockers: [] },
        };
        return Promise.resolve(jsonResponse(answer.body, answer.status));
      }
      if (url.endsWith("/master-password/decline-local-backups"))
        return Promise.resolve(new Response(null, { status: 204 }));
      if (url.endsWith("/backup-service/verification")) {
        return Promise.resolve(
          jsonResponse({ error: "boom" }, routes.verificationStatus ?? 200),
        );
      }
      if (url.endsWith("/backup-service/update")) {
        const status = routes.updateStatus ?? 202;
        return Promise.resolve(
          jsonResponse(status === 202 ? {} : { error: "boom" }, status),
        );
      }
      return Promise.resolve(jsonResponse({}, 202));
    }
    requests.gets.push(url);
    if (url.includes("/backup-check"))
      return Promise.resolve(
        routes.check === null
          ? jsonResponse({ error: "boom" }, 500)
          : jsonResponse(routes.check),
      );
    if (url.includes(`/workspaces/${AGENT_ID}/backups`)) {
      return Promise.resolve(
        jsonResponse({
          // The backend's listing always says where the workspace's backup
          // credentials are kept.
          is_restorable_from_this_device_only: false,
          is_master_password_needed_for_own_storage: false,
          ...(routes.listing ?? {
            is_configured: true,
            snapshots: [
              { snapshot_id: "snap-1", time: "2026-01-01T00:00:00Z" },
            ],
            snapshots_total: 1,
          }),
        }),
      );
    }
    return Promise.resolve(jsonResponse({}, 404));
  });
  return requests;
}

/** Mount the group of the workspace `agentIdOf` answers at each draw. */
async function mountGroup(
  agentIdOf: () => string = () => AGENT_ID,
): Promise<HTMLElement> {
  const root = mountInBody(() => m(BackupGroup, { agentId: agentIdOf() }));
  await settle();
  m.redraw.sync();
  return root;
}

beforeEach(() => {
  const stores = createEmptyStores();
  registerAppContext({ stores, shell: new ShellState(stores) });
  vi.stubGlobal("EventSource", InertEventSource);
});

afterEach(() => {
  clearAppContextForTests();
  document.body.replaceChildren();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("BackupGroup's notice of backups that stay on this computer", () => {
  const LISTING = {
    is_configured: true,
    snapshots: [{ snapshot_id: "snap-1", time: "2026-01-01T00:00:00Z" }],
    snapshots_total: 1,
  };

  it("says they can be restored from this computer only, with a link that opens Settings on the Account tab", async () => {
    stubBackupRoutes({
      check: { check_state: "OK" },
      listing: { ...LISTING, is_restorable_from_this_device_only: true },
    });
    const { stores } = getAppContext();
    stores.workspaces.applyWorkspacesMessage(
      workspacesMessage({
        workspaces: [
          {
            ...workspacesMessage().workspaces[0],
            id: AGENT_ID,
            account_user_id: "user-alice",
          },
        ],
      }),
    );
    vi.spyOn(m.route, "get").mockReturnValue(
      `/settings?account=user-alice&tab=workspace&settings_workspace=${AGENT_ID}&group=backup`,
    );
    const routed = vi.spyOn(m.route, "set").mockImplementation(() => undefined);
    const root = await mountGroup();

    const notice = root.querySelector<HTMLElement>(
      "#backup-restorable-here-only",
    )!;
    expect(notice.textContent).toBe(
      "These backups can be restored from this computer only. Set a master password to restore them from another one.",
    );
    const link = notice.querySelector<HTMLAnchorElement>(
      "#backup-set-master-password-link",
    )!;
    expect(link.textContent).toBe(
      "Set a master password to restore them from another one.",
    );

    link.click();

    expect(routed).toHaveBeenCalledTimes(1);
    const [route, , options] = routed.mock.calls[0];
    expect(options).toEqual({ replace: true });
    const place = new URLSearchParams(String(route).split("?")[1]);
    expect(String(route).split("?")[0]).toBe("/settings");
    expect(place.get("tab")).toBe("account");
    // The window is the workspace's account's, and the Account tab shows no other.
    expect(place.has("settings_account")).toBe(false);
  });

  it("says nothing for a workspace whose backups its record can carry", async () => {
    stubBackupRoutes({
      check: { check_state: "OK" },
      listing: { ...LISTING, is_restorable_from_this_device_only: false },
    });
    const root = await mountGroup();

    expect(root.querySelector("#backup-restorable-here-only")).toBeNull();
    expect(root.textContent).not.toContain("from this computer only");
  });

  it("says nothing when the listing does not say", async () => {
    stubBackupRoutes({ check: { check_state: "OK" }, listing: LISTING });
    const root = await mountGroup();

    expect(root.querySelector("#backup-restorable-here-only")).toBeNull();
  });
});

describe("BackupGroup's question before backups are turned on", () => {
  const ACCOUNT_ID = "user-alice";
  const SET_URL = `/ui/api/accounts/${ACCOUNT_ID}/master-password/set`;
  const DECLINE_URL = `/ui/api/accounts/${ACCOUNT_ID}/master-password/decline-local-backups`;
  /** A workspace with backups off, whose account has yet to answer. */
  const OFF_AND_UNANSWERED = {
    is_configured: false,
    snapshots: [],
    snapshots_total: 0,
    is_master_password_question_raised_by_enabling: true,
  };

  /** The group of a workspace under an account, with what turning backups
   * on or off was asked for: each as the provider and the storage's
   * connection details. */
  async function mountUnderAccount(
    routes: BackupRoutes,
    agentIdOf?: () => string,
  ): Promise<{
    root: HTMLElement;
    requests: RecordedRequests;
    storageChanges: [string, string][];
  }> {
    const requests = stubBackupRoutes(routes);
    const storageChanges: [string, string][] = [];
    vi.spyOn(
      BackupOperationController.prototype,
      "startStorageChange",
    ).mockImplementation((provider, apiKeyEnv) => {
      storageChanges.push([provider, apiKeyEnv]);
    });
    getAppContext().stores.workspaces.applyWorkspacesMessage(
      workspacesMessage({
        workspaces: [
          {
            ...workspacesMessage().workspaces[0],
            id: AGENT_ID,
            account_user_id: ACCOUNT_ID,
          },
        ],
      }),
    );
    const root = await mountGroup(agentIdOf);
    return { root, requests, storageChanges };
  }

  /** Choose where the backups go in the storage form, and save. */
  async function saveStorageAs(
    root: HTMLElement,
    provider: string,
  ): Promise<void> {
    root.querySelector<HTMLElement>("#backup-configure-toggle-btn")!.click();
    m.redraw.sync();
    const select = root.querySelector<HTMLSelectElement>(
      "#backup-provider-select",
    )!;
    select.value = provider;
    select.dispatchEvent(new Event("change"));
    root.querySelector<HTMLElement>("#backup-configure-submit-btn")!.click();
    await settle();
    m.redraw.sync();
  }

  function dialog(): HTMLElement | null {
    return document.querySelector<HTMLElement>("#backups-question-form");
  }

  async function typeAndSet(password: string): Promise<void> {
    for (const id of [
      "backups-question-password",
      "backups-question-confirm",
    ]) {
      const input = document.querySelector<HTMLInputElement>(`#${id}`)!;
      input.value = password;
      input.dispatchEvent(new Event("input"));
    }
    dialog()!.dispatchEvent(new Event("submit", { cancelable: true }));
    await settle();
    m.redraw.sync();
  }

  it("asks whether to set a master password before it turns backups on, and turns nothing on meanwhile", async () => {
    const { root, requests, storageChanges } = await mountUnderAccount({
      check: { check_state: "OK" },
      listing: OFF_AND_UNANSWERED,
    });
    expect(dialog()).toBeNull();

    await saveStorageAs(root, "IMBUE_CLOUD");

    expect(dialog()?.textContent).toContain("Set a master password?");
    expect(buttonLabels(dialog()!)).toEqual([
      "Not now",
      "Set a master password",
    ]);
    expect(storageChanges).toEqual([]);
    expect(requests.posts).toEqual([]);
  });

  it("records Not now for the workspace's account, then turns backups on", async () => {
    const { root, requests, storageChanges } = await mountUnderAccount({
      check: { check_state: "OK" },
      listing: OFF_AND_UNANSWERED,
    });
    await saveStorageAs(root, "IMBUE_CLOUD");

    buttonLabelled(dialog()!, "Not now").click();
    await settle();
    m.redraw.sync();

    expect(requests.posts).toEqual([DECLINE_URL]);
    expect(storageChanges).toEqual([["IMBUE_CLOUD", ""]]);
    expect(dialog()).toBeNull();
  });

  it("sets the master password typed for the workspace's account, then turns backups on", async () => {
    const { root, requests, storageChanges } = await mountUnderAccount({
      check: { check_state: "OK" },
      listing: OFF_AND_UNANSWERED,
    });
    await saveStorageAs(root, "IMBUE_CLOUD");

    await typeAndSet("a long password");

    expect(requests.posts).toEqual([SET_URL]);
    expect(requests.postBodies).toEqual([{ password: "a long password" }]);
    expect(storageChanges).toEqual([["IMBUE_CLOUD", ""]]);
    expect(dialog()).toBeNull();
  });

  it("says why a master password was not set, keeps the question open, and turns nothing on", async () => {
    const { root, storageChanges } = await mountUnderAccount({
      check: { check_state: "OK" },
      listing: OFF_AND_UNANSWERED,
      masterPasswordSet: {
        status: 400,
        body: {
          refusal: "PASSWORD_TOO_SHORT",
          error: "A master password has at least 8 characters",
          removal_blockers: [],
        },
      },
    });
    await saveStorageAs(root, "IMBUE_CLOUD");

    await typeAndSet("short");

    expect(document.querySelector("#backups-question-error")?.textContent).toBe(
      "A master password has at least 8 characters",
    );
    expect(dialog()).not.toBeNull();
    expect(storageChanges).toEqual([]);
  });

  it("turns nothing on when the question is put away, and asks again at the next save", async () => {
    const { root, requests, storageChanges } = await mountUnderAccount({
      check: { check_state: "OK" },
      listing: OFF_AND_UNANSWERED,
    });
    await saveStorageAs(root, "IMBUE_CLOUD");

    document.querySelector<HTMLElement>('button[aria-label="Close"]')!.click();
    m.redraw.sync();

    expect(dialog()).toBeNull();
    expect(storageChanges).toEqual([]);
    expect(requests.posts).toEqual([]);

    root.querySelector<HTMLElement>("#backup-configure-submit-btn")!.click();
    m.redraw.sync();

    expect(dialog()).not.toBeNull();
  });

  it("does not ask again once the account has answered", async () => {
    const { root, storageChanges } = await mountUnderAccount({
      check: { check_state: "OK" },
      listing: OFF_AND_UNANSWERED,
    });
    await saveStorageAs(root, "IMBUE_CLOUD");
    buttonLabelled(dialog()!, "Not now").click();
    await settle();
    m.redraw.sync();

    root.querySelector<HTMLElement>("#backup-configure-submit-btn")!.click();
    m.redraw.sync();

    expect(dialog()).toBeNull();
    expect(storageChanges).toHaveLength(2);
  });

  it("turns nothing on when the answer arrives after the page was left", async () => {
    const { root, requests, storageChanges } = await mountUnderAccount({
      check: { check_state: "OK" },
      listing: OFF_AND_UNANSWERED,
    });
    await saveStorageAs(root, "IMBUE_CLOUD");

    buttonLabelled(dialog()!, "Not now").click();
    m.mount(root, null);
    await settle();

    expect(requests.posts).toEqual([DECLINE_URL]);
    expect(storageChanges).toEqual([]);
  });

  it("turns nothing on when the answer arrives after the page moved on to another workspace", async () => {
    let agentId = AGENT_ID;
    const { root, requests, storageChanges } = await mountUnderAccount(
      { check: { check_state: "OK" }, listing: OFF_AND_UNANSWERED },
      () => agentId,
    );
    await saveStorageAs(root, "IMBUE_CLOUD");

    buttonLabelled(dialog()!, "Not now").click();
    agentId = "agent-22";
    m.redraw.sync();
    await settle();

    expect(requests.posts).toEqual([DECLINE_URL]);
    expect(storageChanges).toEqual([]);
  });

  it.each([
    [
      "an account that has a master password, or answered Not now",
      {
        ...OFF_AND_UNANSWERED,
        is_master_password_question_raised_by_enabling: false,
      },
      "IMBUE_CLOUD",
    ],
    [
      "a listing that does not say",
      { is_configured: false, snapshots: [], snapshots_total: 0 },
      "IMBUE_CLOUD",
    ],
    [
      "backups that are already on, whose destination is changed",
      {
        ...OFF_AND_UNANSWERED,
        is_configured: true,
        snapshots: [{ snapshot_id: "snap-1", time: "2026-01-01T00:00:00Z" }],
        snapshots_total: 1,
      },
      "IMBUE_CLOUD",
    ],
    ["backups that are turned off", OFF_AND_UNANSWERED, "NONE"],
  ])("asks nothing of %s", async (_case, listing, provider) => {
    const { root, storageChanges } = await mountUnderAccount({
      check: { check_state: "OK" },
      listing,
    });

    await saveStorageAs(root, provider);

    expect(dialog()).toBeNull();
    expect(storageChanges).toEqual([[provider, ""]]);
  });
});

describe("BackupGroup", () => {
  it("offers Update backup software in the problems' row, and starts the update from there", async () => {
    const { posts } = stubBackupRoutes({
      check: {
        check_state: "PROBLEMS",
        problems: ["SERVICE_NOT_RUNNING"],
        check_detail: "host-backup: FATAL",
      },
    });
    const root = await mountGroup();
    const problems = root.querySelector<HTMLElement>("#backup-problems")!;

    expect(problems.textContent).toContain(
      "The backup software in this workspace is not running.",
    );
    expect(root.querySelectorAll("#backup-update-btn")).toHaveLength(1);
    expect(buttonLabels(problems)).toEqual([
      "See details",
      "Update backup software",
    ]);
    expect(primaryButtonLabels(root)).toEqual(["Update backup software"]);

    buttonLabelled(problems, "Update backup software").click();
    await settle();

    expect(posts).toEqual([
      `/api/v1/workspaces/${AGENT_ID}/backup-service/update`,
    ]);
  });

  it("keeps Update backup software out of the problems' row when the only problem is backups being off", async () => {
    stubBackupRoutes({
      check: { check_state: "PROBLEMS", problems: ["NOT_CONFIGURED"] },
    });
    const root = await mountGroup();
    const problems = root.querySelector<HTMLElement>("#backup-problems")!;

    expect(problems.textContent).toContain(
      "Backups are turned off for this workspace.",
    );
    expect(problems.querySelectorAll("button")).toHaveLength(0);
    expect(root.querySelector("#backup-update-btn")).not.toBeNull();
  });

  it("says a failed verification change with its response behind See details and a bug report", async () => {
    const { posts } = stubBackupRoutes({
      check: { check_state: "OK" },
      verificationStatus: 500,
    });
    const root = await mountGroup();

    buttonLabelled(root, "Disable").click();
    await settle();
    m.redraw.sync();
    const notice = root.querySelector<HTMLElement>(
      "#backup-verification-error",
    )!;

    expect(notice.textContent).toContain(
      "Could not change the verification setting. Try again.",
    );
    buttonLabelled(notice, "See details").click();
    m.redraw.sync();
    expect(notice.textContent).toContain("HTTP 500");
    expect(buttonLabelled(notice, "Report a bug")).toBeDefined();
    expect(posts).toEqual([
      `/api/v1/workspaces/${AGENT_ID}/backup-service/verification`,
    ]);
  });

  it("retries a failed verification change as its main button, sending the same change again", async () => {
    const requests = stubBackupRoutes({
      check: { check_state: "OK", is_verification_enabled: true },
      verificationStatus: 500,
    });
    const root = await mountGroup();

    buttonLabelled(root, "Disable").click();
    await settle();
    m.redraw.sync();
    const notice = root.querySelector<HTMLElement>(
      "#backup-verification-error",
    )!;

    expect(primaryButtonLabels(root)).toEqual(["Try again"]);
    expect(buttonLabels(notice).indexOf("Try again")).toBeLessThan(
      buttonLabels(notice).indexOf("Report a bug"),
    );

    buttonLabelled(notice, "Try again").click();
    await settle();

    expect(requests.postBodies).toEqual([
      { enabled: false },
      { enabled: false },
    ]);
  });

  it("says that the window's login has lapsed when that refused a verification change, and offers no retry of it", async () => {
    stubBackupRoutes({
      check: { check_state: "OK", is_verification_enabled: true },
      verificationStatus: 401,
    });
    const root = await mountGroup();

    buttonLabelled(root, "Disable").click();
    await settle();
    m.redraw.sync();
    const notice = root.querySelector<HTMLElement>(
      "#backup-verification-error",
    )!;

    expect(notice.textContent).toContain(
      "Imbue Studio needs to restart to reconnect this window.",
    );
    expect(buttonLabels(notice)).not.toContain("Try again");
  });

  it("gives an unreadable backup listing one notice and one retry, which reads the missing check again too", async () => {
    const requests = stubBackupRoutes({
      check: null,
      listing: {
        is_configured: true,
        snapshots: [],
        snapshots_error: "restic snapshots failed (exit 1)",
      },
    });
    const root = await mountGroup();

    expect(root.textContent).toContain(
      "Imbue Studio couldn't check this workspace's backups.",
    );
    expect(root.querySelector("#backup-history-error")).toBeNull();
    expect(root.querySelector("#backup-check-missing")).toBeNull();
    const retries = buttonLabels(root).filter(
      (label) => label === "Check again" || label === "Try again",
    );
    expect(retries).toEqual(["Check again"]);
    expect(primaryButtonLabels(root)).toEqual(["Check again"]);

    requests.gets.length = 0;
    buttonLabelled(root, "Check again").click();
    await settle();

    // The listing asks the workspace what it serves before it asks this
    // computer, and the check is read beside it.
    expect([...requests.gets].sort()).toEqual([
      `/api/v1/workspaces/${AGENT_ID}/backup-check`,
      `/api/v1/workspaces/${AGENT_ID}/backups?limit=5`,
      `/ui/api/passthrough/workspace/${AGENT_ID}/system_interface/api/workspace/status`,
    ]);
  });

  it("keeps a missing check verdict's retry secondary while the history's own error leads", async () => {
    stubBackupRoutes({
      check: null,
      listing: {
        is_configured: true,
        is_backing_up: true,
        snapshots: [],
        snapshots_error: "restic snapshots failed (exit 1)",
      },
    });
    const root = await mountGroup();

    expect(root.querySelector("#backup-status-error")).toBeNull();
    expect(root.querySelector("#backup-history-error")).not.toBeNull();
    expect(root.querySelector("#backup-check-missing")).not.toBeNull();
    expect(primaryButtonLabels(root)).toEqual(["Try again"]);
  });

  it("keeps a missing check verdict's retry secondary while a failed backup task leads", async () => {
    stubBackupRoutes({ check: null, updateStatus: 500 });
    const root = await mountGroup();
    expect(primaryButtonLabels(root)).toEqual(["Check again"]);

    buttonLabelled(root, "Update backup software").click();
    await settle();
    m.redraw.sync();

    expect(root.querySelector("#backup-check-missing")).not.toBeNull();
    expect(
      root.querySelector("#backup-operation-error")?.textContent,
    ).toContain("Couldn't update this workspace's backup software.");
    expect(primaryButtonLabels(root)).toEqual(["Try again"]);
  });

  it("keeps a missing check verdict's retry secondary while a failed verification change leads", async () => {
    stubBackupRoutes({ check: null, verificationStatus: 500 });
    const root = await mountGroup();

    buttonLabelled(root, "Disable").click();
    await settle();
    m.redraw.sync();

    expect(root.querySelector("#backup-check-missing")).not.toBeNull();
    expect(root.querySelector("#backup-verification-error")).not.toBeNull();
    expect(primaryButtonLabels(root)).toEqual(["Try again"]);
  });
});
