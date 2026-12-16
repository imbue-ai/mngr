import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests } from "../../app-context";
import type { CreateFormDefaults, LandingExtras } from "../../models/create";
import { errorDialogs } from "../../models/errorDialog";
import { onboardingProgress } from "../../models/onboarding";
import { webLogin } from "../../models/webLogin";
import type { UiAccountEntry } from "../../platform/feed/messages";
import type { AnyVnode, SentRequest } from "../../testing";
import {
  accountEntry,
  accountsMessage,
  allText,
  attrsOf,
  byId,
  collectVnodes,
  createFormDefaults,
  createFormDefaultsWithMasterPassword,
  jsonResponse,
  recordingFetch,
  renderDeep,
  required,
  sentRequest,
  settle,
  updatesShell,
  withAttr,
  workspacesMessage,
} from "../../testing";
import {
  isMasterPasswordRemovedBannerDue,
  isUnlockBannerDue,
  otherAccountsWithWorkspaces,
  shouldRedirectToStartFlow,
} from "./LandingPage";
import {
  ALICE,
  ALICES_FORM_ACCOUNT,
  initLandingPage,
  initPageOnAlicesHub,
  routeAt,
  SETTLED_LANDING_EXTRAS,
} from "./LandingPage.testing";
import { CloudAccountsModal } from "./create/CloudAccountsModal";
import { AccountProviders, ComputerProviders } from "./settings/Providers";
import {
  accountProvidersEntry,
  deviceProviderEntriesWithLimaFailed,
  erroredConnectionEntry,
  localProvidersEntry,
  profileMissingConnectionEntry,
  providersMessage,
} from "./settings/Providers.testing";


afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  clearAppContextForTests();
  onboardingProgress.seed(true);
});

describe("shouldRedirectToStartFlow", () => {

  it("sends an install that never finished onboarding to the start flow once discovery finds nothing", () => {
    expect(shouldRedirectToStartFlow(false, false, SETTLED_LANDING_EXTRAS)).toBe(true);
  });

  it("never redirects a completed install, an install with a workspace under any account, or an unfinished discovery", () => {
    expect(shouldRedirectToStartFlow(true, false, SETTLED_LANDING_EXTRAS)).toBe(false);
    expect(shouldRedirectToStartFlow(false, true, SETTLED_LANDING_EXTRAS)).toBe(false);
    expect(shouldRedirectToStartFlow(false, false, null)).toBe(false);
    expect(shouldRedirectToStartFlow(false, false, { ...SETTLED_LANDING_EXTRAS, is_discovery_complete: false })).toBe(false);
  });
});

describe("otherAccountsWithWorkspaces", () => {
  // Labelled by email, as the account menu labels them, whatever name the account carries.
  const ALICE = accountEntry({ user_id: "user-alice", email: "alice@example.com", display_name: "Alice Liddell" });
  const BOB = accountEntry({ user_id: "user-bob", email: "bob@example.com", display_name: "Bob" });
  const GONE = accountEntry({ user_id: "user-gone", email: "gone@example.com" });

  it("lists every other account with workspaces, signed in, signed out, then the local account, and skips the window's own", () => {
    const counts = { "user-alice": 4, "user-bob": 0, "user-gone": 1, local: 2 };

    expect(otherAccountsWithWorkspaces("user-bob", counts, [ALICE, BOB], [GONE])).toEqual([
      { accountId: "user-alice", label: "alice@example.com", workspaceCount: 4 },
      { accountId: "user-gone", label: "gone@example.com", workspaceCount: 1 },
      { accountId: "local", label: "Local account", workspaceCount: 2 },
    ]);
    expect(otherAccountsWithWorkspaces("local", counts, [ALICE, BOB], [GONE]).map((other) => other.accountId)).toEqual([
      "user-alice",
      "user-gone",
    ]);
  });
});

describe("isMasterPasswordRemovedBannerDue", () => {
  const aliceRemoved = {
    ...SETTLED_LANDING_EXTRAS,
    master_password_removed_account_emails: ["alice@example.com"],
  };

  it("is due exactly when the loaded extras are the window's account's answer and name its master password as removed elsewhere", () => {
    expect(isMasterPasswordRemovedBannerDue(aliceRemoved, "user-alice", "user-alice")).toBe(true);
  });

  it("stays down for another window's answer, an answer that names none, or no answer yet", () => {
    expect(isMasterPasswordRemovedBannerDue(aliceRemoved, "user-alice", "local")).toBe(false);
    expect(isMasterPasswordRemovedBannerDue(SETTLED_LANDING_EXTRAS, "local", "local")).toBe(false);
    expect(isMasterPasswordRemovedBannerDue(null, null, "user-alice")).toBe(false);
  });
});

describe("isUnlockBannerDue", () => {
  const aliceLocked = { ...SETTLED_LANDING_EXTRAS, locked_account_emails: ["alice@example.com"] };

  it("is due exactly when the loaded extras are the window's account's answer and name it locked", () => {
    expect(isUnlockBannerDue(aliceLocked, "user-alice", "user-alice")).toBe(true);
  });

  it("stays down for another window's answer, an unlocked answer, or no answer yet", () => {
    expect(isUnlockBannerDue(aliceLocked, "user-alice", "local")).toBe(false);
    expect(isUnlockBannerDue(SETTLED_LANDING_EXTRAS, "local", "local")).toBe(false);
    expect(isUnlockBannerDue(null, null, "user-alice")).toBe(false);
  });
});

describe("the unlock banner", () => {
  const aliceLocked = { ...SETTLED_LANDING_EXTRAS, locked_account_emails: ["alice@example.com"] };
  const UNLOCK_PATH = "/ui/api/accounts/user-alice/master-password/unlock";

  /** The page on Alice's hub with her account locked, every request recorded, and an unlock answered by `unlock`. */
  async function initLockedPage(unlock: () => Response) {
    const requests: SentRequest[] = [];
    const fetchImpl = (url: string, init?: RequestInit): Promise<Response> => {
      requests.push(sentRequest(url, init));
      return Promise.resolve(url === UNLOCK_PATH ? unlock() : jsonResponse(aliceLocked));
    };
    const page = initPageOnAlicesHub({ fetchImpl });
    await settle();
    return { ...page, requests };
  }

  /** Type `password` into the banner and submit its form, as Enter in the field and a press of Unlock both do.
   * Answers whether the submit was kept from loading the page again. */
  async function submitUnlock(view: () => m.Vnode, password: string): Promise<boolean> {
    const rendered = renderDeep(view());
    (attrsOf(required(byId(rendered, "sync-unlock-password"))).oninput as (event: unknown) => void)({
      target: { value: password },
    });
    let isDefaultPrevented = false;
    (attrsOf(required(byId(rendered, "sync-unlock-form"))).onsubmit as (event: unknown) => void)({
      preventDefault: () => {
        isDefaultPrevented = true;
      },
    });
    await settle();
    return isDefaultPrevented;
  }

  it("is a form whose field and submit button are its own, so Enter in the field submits it", async () => {
    const { view } = await initLockedPage(() => jsonResponse({ state: "SET", removal_blockers: [] }));

    const form = required(byId(renderDeep(view()), "sync-unlock-form"));

    expect(form.tag).toBe("form");
    expect(attrsOf(required(byId(form, "sync-unlock-password"))).type).toBe("password");
    const button = required(byId(form, "sync-unlock-btn"));
    expect(button.tag).toBe("button");
    expect(attrsOf(button).type).toBe("submit");
    expect(attrsOf(button).onclick).toBeUndefined();
  });

  it("enters the master password of the window's account alone, as typed, and reads the extras again once it is taken", async () => {
    const { view, requests } = await initLockedPage(() => jsonResponse({ state: "SET", removal_blockers: [] }));

    expect(await submitUnlock(view, " hunter22 ")).toBe(true);

    expect(requests.filter((request) => request.method === "POST")).toEqual([
      { url: UNLOCK_PATH, method: "POST", body: { password: " hunter22 " } },
    ]);
    expect(requests.filter((request) => request.url.includes("landing-extras"))).toHaveLength(2);
    expect(attrsOf(required(byId(renderDeep(view()), "sync-unlock-password"))).value).toBe("");
  });

  it("says why a password was not taken, and keeps it in the field", async () => {
    const { view, requests } = await initLockedPage(() =>
      jsonResponse({ refusal: "WRONG_PASSWORD", error: "That is not the account's master password" }, 403),
    );

    await submitUnlock(view, "not it");

    const rendered = renderDeep(view());
    const alert = required(
      withAttr(byId(rendered, "sync-unlock-banner"), "role").find((vnode) => attrsOf(vnode).role === "alert"),
    );
    expect(allText(alert)).toBe("That is not the account's master password");
    expect(attrsOf(required(byId(rendered, "sync-unlock-password"))).value).toBe("not it");
    expect(requests.filter((request) => request.url.includes("landing-extras"))).toHaveLength(1);
  });
});

describe("the notice of a master password removed elsewhere", () => {
  const aliceRemoved = {
    ...SETTLED_LANDING_EXTRAS,
    master_password_removed_account_emails: ["alice@example.com"],
  };

  it("names the window's account, asks for no password, and opens Settings' Account tab", async () => {
    const { view, shell } = initPageOnAlicesHub({ fetchImpl: () => Promise.resolve(jsonResponse(aliceRemoved)) });
    const openSettings = vi.spyOn(shell, "openSettings").mockImplementation(() => undefined);
    await settle();

    const rendered = renderDeep(view());
    expect(allText(required(byId(rendered, "master-password-removed-banner")))).toContain("alice@example.com");
    expect(byId(rendered, "sync-unlock-banner")).toBeUndefined();

    (attrsOf(required(byId(rendered, "master-password-removed-review-btn"))).onclick as () => void)();

    expect(openSettings).toHaveBeenCalledWith({ tab: "account" });
  });
});

describe("the landing extras fetch", () => {
  /** The page initialized in a window on Alice's hub, with every URL it fetches recorded. */
  function initRecordedPage() {
    const recorder = recordingFetch();
    return { ...initPageOnAlicesHub({ fetchImpl: recorder.fetchImpl }), recorder };
  }

  it("asks for the window's account", () => {
    const { recorder } = initRecordedPage();

    expect(recorder.requests).toContain(
      "/ui/api/create/landing-extras?account=user-alice",
    );
  });

  it("re-asks for the new account when the window's account changes, and only then", () => {
    const { page, vnode, shell, recorder } = initRecordedPage();

    shell.accountId = "local";
    page.onupdate?.call(page, vnode as m.VnodeDOM);
    // A redraw without an account change must not re-ask.
    page.onupdate?.call(page, vnode as m.VnodeDOM);

    expect(
      recorder.requests.filter((url) => url.includes("landing-extras")),
    ).toEqual([
      "/ui/api/create/landing-extras?account=user-alice",
      "/ui/api/create/landing-extras?account=local",
    ]);
  });

  it("says a failed fetch in place, with Retry re-asking and a report offered", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    updatesShell({}, false);
    const recorder = recordingFetch((url) =>
      url.includes("landing-extras")
        ? Promise.reject(new TypeError("Failed to fetch"))
        : Promise.resolve(jsonResponse({})),
    );
    const { view } = initLandingPage(recorder.fetchImpl);
    await vi.waitFor(() =>
      expect(byId(view(), "landing-extras-error")).toBeDefined(),
    );
    const notice = renderDeep(byId(view(), "landing-extras-error"));

    expect(allText(notice)).toContain("Could not load workspace details.");
    expect(allText(notice)).toContain("Report a bug");
    const retry = collectVnodes(notice).find(
      (vnode) => vnode.tag === "button" && allText(vnode) === "Retry",
    );
    (attrsOf(retry!).onclick as () => void)();
    expect(
      recorder.requests.filter((url) => url.includes("landing-extras")),
    ).toHaveLength(2);
  });
});

describe("the hub's create control", () => {
  const ALICE = accountEntry({ user_id: "user-alice", email: "alice@example.com" });

  /** The page drawn in a window on `accountId`, with Alice the one account signed in. */
  function draw(accountId: string): m.Children {
    const shell = updatesShell({}, false);
    shell.stores.accounts.applyAccountsMessage(accountsMessage([ALICE], accountId));
    shell.accountId = accountId;
    return initLandingPage(recordingFetch().fetchImpl).view();
  }

  it.each([
    ["a signed-in account", ALICE.user_id],
    ["the device", "local"],
  ])("offers Create on %s's hub, linking to that account's create page", (_name, accountId) => {
    const root = draw(accountId);

    expect(byId(root, "landing-sign-in")).toBeUndefined();
    const create = byId(root, "landing-create");
    expect(create).toBeDefined();
    expect(attrsOf(create!).href).toBe(`/account/${accountId}/create`);
  });

  it("offers to sign in again, in place of Create, on a signed-out account's hub", () => {
    const start = vi.spyOn(webLogin, "start").mockResolvedValue(undefined);
    const root = draw("user-gone");

    expect(byId(root, "landing-create")).toBeUndefined();
    const signIn = byId(root, "landing-sign-in");
    expect(signIn).toBeDefined();
    (attrsOf(signIn!).onclick as () => void)();
    expect(start).toHaveBeenCalledTimes(1);
  });
});

interface DeviceHubOptions {
  signedIn: UiAccountEntry[];
  countByAccountId: Record<string, number>;
  restorableIds?: string[];
  /** What the extras fetch answers (settled discovery by default); a TypeError fails it. */
  extras?: LandingExtras | TypeError;
}

/** The device's home page with none of its own, `countByAccountId` install-wide, before its extras land. */
function initDeviceHub(options: DeviceHubOptions) {
  const extras = options.extras ?? SETTLED_LANDING_EXTRAS;
  const shell = updatesShell({}, false);
  shell.stores.accounts.applyAccountsMessage(accountsMessage(options.signedIn, "local"));
  shell.stores.workspaces.applyWorkspacesMessage(
    workspacesMessage({
      workspaces: [],
      workspace_count_by_account_id: options.countByAccountId,
      restorable_workspace_ids: options.restorableIds ?? [],
    }),
  );
  shell.accountId = "local";
  const backend = recordingFetch((url) => {
    // The device's create form names no account.
    if (url.startsWith("/ui/api/create/form-defaults")) return Promise.resolve(jsonResponse(createFormDefaults({ account: null })));
    return extras instanceof TypeError ? Promise.reject(extras) : Promise.resolve(jsonResponse(extras));
  });
  const { page, vnode, routeSet, redraw, view } = initLandingPage(backend.fetchImpl);
  return { shell, page, vnode, routeSet, redraw, view, requests: backend.requests };
}

/** The device's home page once discovery settled with none of its own, `countByAccountId` install-wide. */
async function initSettledDeviceHub(options: DeviceHubOptions) {
  const hub = initDeviceHub(options);
  await vi.waitFor(() => expect(hub.redraw).toHaveBeenCalled());
  return hub;
}

describe("the other-accounts notice", () => {
  const ALICE = accountEntry({ user_id: "user-alice", email: "alice@example.com", display_name: "Alice Liddell" });

  async function drawSettledDeviceHub(countByAccountId: Record<string, number>) {
    const { shell, view } = await initSettledDeviceHub({ signedIn: [ALICE], countByAccountId });
    return { shell, root: view() };
  }

  it("offers the account that has workspaces by its email, and choosing it switches the window", async () => {
    const { shell, root } = await drawSettledDeviceHub({ "user-alice": 4 });
    const switchAccount = vi.spyOn(shell, "switchAccount").mockResolvedValue(undefined);

    const notice = byId(root, "landing-other-accounts");
    expect(notice).toBeDefined();
    const offers = withAttr(notice, "data-account-id");
    expect(offers.map((offer) => attrsOf(offer)["data-account-id"])).toEqual(["user-alice"]);
    expect(allText(offers[0])).toBe("alice@example.com · 4 workspaces");
    (attrsOf(offers[0]).onclick as () => void)();
    expect(switchAccount).toHaveBeenCalledWith("user-alice");
  });

  it("is absent when no other account has workspaces", async () => {
    const { root } = await drawSettledDeviceHub({});

    expect(byId(root, "landing-other-accounts")).toBeUndefined();
  });

  it("waits for the new account's extras after a hub switch instead of reading the device's", async () => {
    const { shell, view } = await initSettledDeviceHub({ signedIn: [ALICE], countByAccountId: { local: 1 } });

    shell.accountId = ALICE.user_id;
    const root = view();

    expect(allText(root)).toContain("Discovering workspaces...");
    expect(byId(root, "landing-other-accounts")).toBeUndefined();
  });
});

describe("the start-flow hand-over", () => {
  /** Where the device's empty home page sends an install that never finished onboarding. */
  async function routeAfterSettledDiscovery(countByAccountId: Record<string, number>, restorableIds: string[]) {
    onboardingProgress.seed(false);
    const { page, vnode, routeSet } = await initSettledDeviceHub({ signedIn: [], countByAccountId, restorableIds });
    page.onupdate?.call(page, vnode as m.VnodeDOM);
    return routeSet.mock.calls.map((call) => call[0]);
  }

  it("hands an install with no workspace anywhere over to the start flow", async () => {
    expect(await routeAfterSettledDiscovery({}, [])).toEqual(["/start"]);
  });

  it("keeps the page when another account has rows", async () => {
    expect(await routeAfterSettledDiscovery({ "user-alice": 2 }, [])).toEqual([]);
  });

  it("keeps the page while a workspace is not re-listed yet", async () => {
    expect(await routeAfterSettledDiscovery({}, ["agent-0a1b"])).toEqual([]);
  });
});

describe("the device's home page opened to create a workspace (?arrive=create)", () => {
  /** Where the device's home page, opened with the ask over an empty list, goes once `extras` land (or their
   * fetch fails with it). */
  async function routeOnceExtrasLand(extras: LandingExtras | TypeError): Promise<string[]> {
    routeAt("/account/local/?arrive=create");
    const { page, vnode, routeSet, redraw } = initDeviceHub({ signedIn: [], countByAccountId: {}, extras });
    // Before the extras land, the computer may still be discovering what the list holds.
    page.oncreate?.call(page, vnode as m.VnodeDOM);
    expect(routeSet).not.toHaveBeenCalled();
    await vi.waitFor(() => expect(redraw).toHaveBeenCalled());
    page.onupdate?.call(page, vnode as m.VnodeDOM);
    return routeSet.mock.calls.map((call) => String(call[0]));
  }

  it("waits while discovery has not finished", async () => {
    expect(await routeOnceExtrasLand({ ...SETTLED_LANDING_EXTRAS, is_discovery_complete: false })).toEqual([]);
  });

  it("opens the create form once discovery has finished with nothing found, there being no account to start a workspace under", async () => {
    const logged = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    routeAt("/account/local/?arrive=create");
    const { page, vnode, routeSet, redraw, requests } = initDeviceHub({ signedIn: [], countByAccountId: {} });
    await vi.waitFor(() => expect(redraw).toHaveBeenCalled());

    page.onupdate?.call(page, vnode as m.VnodeDOM);

    await vi.waitFor(() => expect(routeSet).toHaveBeenCalledTimes(2));
    expect(routeSet.mock.calls).toEqual([
      ["/account/local/", undefined, { replace: true }],
      ["/account/local/create", undefined, { replace: true }],
    ]);
    expect(requests).not.toContain("/api/v1/workspaces");
    expect(logged).toHaveBeenCalledWith(
      "The first workspace's create form defaults name no account to create under",
      "local",
      null,
    );
  });

  it("waits while the extras cannot be read, which may yet say discovery is running", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);

    expect(await routeOnceExtrasLand(new TypeError("Failed to fetch"))).toEqual([]);
  });

  it("keeps the page for a workspace discovery has yet to re-list, and takes the ask out without waiting", () => {
    routeAt("/account/local/?arrive=create");
    const { page, vnode, routeSet } = initDeviceHub({
      signedIn: [],
      countByAccountId: {},
      restorableIds: ["agent-0a1b"],
      extras: { ...SETTLED_LANDING_EXTRAS, has_restorable_workspaces: true },
    });

    page.oncreate?.call(page, vnode as m.VnodeDOM);

    expect(routeSet.mock.calls.map((call) => String(call[0]))).toEqual(["/account/local/"]);
  });

  it("keeps the page for a destroy that failed after its host went, and takes the ask out", async () => {
    const orphan = { agent_id: "agent-gone", name: "gone", accent: "#112233" };
    expect(
      await routeOnceExtrasLand({ ...SETTLED_LANDING_EXTRAS, orphaned_failed_destroys: [orphan] }),
    ).toEqual(["/account/local/"]);
  });

  it("keeps the page when another of the computer's accounts has a workspace, without waiting for discovery", () => {
    routeAt("/account/local/?arrive=create");
    const { page, vnode, routeSet } = initDeviceHub({ signedIn: [], countByAccountId: { "user-alice": 2 } });

    page.oncreate?.call(page, vnode as m.VnodeDOM);

    expect(routeSet.mock.calls.map((call) => String(call[0]))).toEqual(["/account/local/"]);
  });

  it("leaves an install that never finished onboarding to the start flow", async () => {
    onboardingProgress.seed(false);

    expect(await routeOnceExtrasLand(SETTLED_LANDING_EXTRAS)).toEqual(["/start"]);
  });
});

describe("an account's home page on a computer opened to create a workspace (?arrive=create)", () => {
  /** Alice's empty home page opened with the ask, its create form's defaults `defaults`; each create is accepted. */
  async function openEmptyAsked(defaults: CreateFormDefaults) {
    routeAt("/account/user-alice/?arrive=create");
    const creates: string[] = [];
    const opened = initPageOnAlicesHub({
      isListRead: false,
      fetchImpl: (url: string) => {
        if (url.startsWith("/ui/api/create/form-defaults")) return Promise.resolve(jsonResponse(defaults));
        if (url === "/api/v1/workspaces") {
          creates.push(url);
          return Promise.resolve(jsonResponse({ operation_id: "attempt-1" }, 202));
        }
        return Promise.resolve(jsonResponse(SETTLED_LANDING_EXTRAS));
      },
    });
    opened.shell.stores.workspaces.applyWorkspacesMessage(workspacesMessage({ workspaces: [], restorable_workspace_ids: [] }));
    await vi.waitFor(() => expect(opened.redraw).toHaveBeenCalled());
    opened.page.onupdate?.call(opened.page, opened.vnode as m.VnodeDOM);
    return { ...opened, creates };
  }

  it("starts the first workspace once discovery has finished, and follows it", async () => {
    const { routeSet, creates } = await openEmptyAsked(createFormDefaults({ account: ALICES_FORM_ACCOUNT }));

    await vi.waitFor(() => expect(routeSet).toHaveBeenCalledTimes(2));
    expect(creates).toHaveLength(1);
    expect(routeSet.mock.calls[1]).toEqual(["/creating/attempt-1", undefined, { replace: true }]);
  });

  it("leaves to the form a first workspace whose create would ask about a master password", async () => {
    const { routeSet, creates } = await openEmptyAsked(
      createFormDefaultsWithMasterPassword(false, false, {
        account: ALICES_FORM_ACCOUNT,
        is_first_run_local: true,
        local_launch_mode: "LIMA",
      }),
    );

    await vi.waitFor(() => expect(routeSet).toHaveBeenCalledTimes(2));
    expect(creates).toEqual([]);
    expect(routeSet.mock.calls[1]).toEqual(["/account/user-alice/create", undefined, { replace: true }]);
  });
});

/** The raised error dialog, with a host attached so the queue keeps it rather than alerting. */
function withDialogHost(): { current: () => typeof errorDialogs.current; release: () => void } {
  errorDialogs.attachHost();
  return {
    current: () => errorDialogs.current,
    release: () => {
      while (errorDialogs.current !== null) errorDialogs.dismiss();
      errorDialogs.detachHost();
    },
  };
}

describe("a remote row's access chip", () => {
  const REMOTE = {
    id: "agent-remote1",
    name: "far away",
    accent: "#112233",
    host_id: "host-remote1",
    is_backend_unreachable: false,
    supports_shutdown: true,
    liveness: "",
    account: "",
    create_attempt_state: "",
    is_remote: true,
    remote_kind: "cloud",
    location: "team aws (AWS)",
  };

  function drawRemoteRow(state: string, detail: string | null) {
    const shell = updatesShell({}, false);
    shell.stores.workspaces.applyWorkspacesMessage(
      workspacesMessage({ workspaces: [REMOTE], remote_workspace_states: { [REMOTE.id]: { state, detail } } }),
    );
    shell.accountId = "local";
    const root = initLandingPage(recordingFetch(() => Promise.resolve(jsonResponse(SETTLED_LANDING_EXTRAS))).fetchImpl).view();
    // The chip is drawn through the badge component; the reader sees its span.
    return withAttr(renderDeep(root), "data-remote-state");
  }

  it("opens the styled error dialog for a failed setup, with the server's detail behind See details", () => {
    const dialogs = withDialogHost();
    try {
      const detail = "Could not write the host access material: [Errno 28] No space left on device";
      const [chip] = drawRemoteRow("error", detail);

      expect(chip.tag).toBe("button");
      expect(allText(chip)).not.toContain("Errno");
      expect(String(attrsOf(chip)["data-tooltip"])).not.toContain("Errno");
      (attrsOf(chip).onclick as () => void)();
      expect(dialogs.current()?.error.message).toContain("Setting up this computer's access to this workspace failed.");
      expect(dialogs.current()?.error.details).toBe(detail);
    } finally {
      dialogs.release();
    }
  });

  it("explains a state with nothing to show behind it on hover only", () => {
    const [chip] = drawRemoteRow("unreachable", null);

    expect(chip.tag).toBe("span");
    expect(attrsOf(chip).onclick).toBeUndefined();
    expect(String(attrsOf(chip)["data-tooltip"])).toContain("can't reach this workspace from this computer");
  });
});

describe("a Start that fails", () => {
  const STOPPED = {
    id: "agent-stopped1",
    name: "Fox",
    accent: "#112233",
    host_id: "host-stopped1",
    is_backend_unreachable: false,
    supports_shutdown: true,
    liveness: "STOPPED",
    account: "",
    create_attempt_state: "",
  };

  it("offers Try again in its dialog, which starts the workspace again", async () => {
    const dialogs = withDialogHost();
    try {
      const shell = updatesShell({}, false);
      shell.stores.workspaces.applyWorkspacesMessage(workspacesMessage({ workspaces: [STOPPED] }));
      shell.accountId = "local";
      const fetches = recordingFetch((url) =>
        Promise.resolve(
          url.endsWith("/start")
            ? jsonResponse({ error: "Could not start the workspace host: container exited (137)" }, 502)
            : jsonResponse(SETTLED_LANDING_EXTRAS),
        ),
      );
      const { view } = initLandingPage(fetches.fetchImpl);
      const startButton = collectVnodes(view()).find((vnode) => attrsOf(vnode)["aria-label"] === "Start workspace");
      (attrsOf(startButton as AnyVnode).onclick as (event: { stopPropagation: () => void }) => void)({
        stopPropagation: () => undefined,
      });

      await vi.waitFor(() => expect(dialogs.current()).not.toBeNull());
      // The title names what failed, so the sentence under it says only what
      // the user can do about it.
      expect(dialogs.current()?.title).toBe('Couldn\'t start "Fox"');
      expect(dialogs.current()?.error.message).toBe("Try again. If this persists, report a bug.");
      expect(dialogs.current()?.error.details).toContain("container exited (137)");
      const tryAgain = dialogs.current()?.actions?.[0];
      expect(tryAgain?.label).toBe("Try again");
      // The dialog closes itself before running a button's action.
      errorDialogs.dismiss();
      tryAgain?.onclick();

      await vi.waitFor(() => expect(dialogs.current()).not.toBeNull());
      expect(fetches.requests.filter((url) => url.endsWith("/start"))).toHaveLength(2);
    } finally {
      dialogs.release();
    }
  });
});

describe("the home page and the providers", () => {
  it("draws no providers panel, count, notice or link, even while a provider and a connection need attention", () => {
    const { fetchImpl, requests } = recordingFetch(() => Promise.resolve(jsonResponse(SETTLED_LANDING_EXTRAS)));
    const { shell, view } = initPageOnAlicesHub({ fetchImpl });
    shell.stores.providers.applyProvidersMessage(
      providersMessage({
        accounts: [
          accountProvidersEntry({ user_id: ALICE.user_id, email: ALICE.email, connections: [erroredConnectionEntry()] }),
          localProvidersEntry([profileMissingConnectionEntry()]),
        ],
        device_providers: deviceProviderEntriesWithLimaFailed(),
      }),
    );

    const page = view();
    const drawn = renderDeep(page);

    expect(byId(drawn, "landing-providers")).toBeUndefined();
    expect(byId(drawn, "account-providers")).toBeUndefined();
    expect(byId(drawn, "computer-providers")).toBeUndefined();
    for (const hook of ["data-provider-name", "data-connection-instance", "data-account-section"]) {
      expect(withAttr(drawn, hook), hook).toEqual([]);
    }
    for (const component of [AccountProviders, ComputerProviders, CloudAccountsModal]) {
      expect(collectVnodes(page).some((vnode) => vnode.tag === component)).toBe(false);
    }
    const text = allText(drawn);
    expect(text).not.toMatch(/providers?\b/i);
    expect(text).not.toContain("need attention");
    expect(text).not.toContain("needs attention");
    expect(text).not.toContain("Add connection");
    expect(text).not.toContain("limactl list timed out");
    expect(text).not.toContain("The SSO session for profile 'work' has expired");
    // Nothing of the connection form is read for a page that offers none.
    expect(requests.filter((url) => url.includes("form-defaults") || url.includes("cloud-accounts"))).toEqual([]);
  });
});
