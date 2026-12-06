import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests, registerAppContext } from "../../app-context";
import type { AppContext } from "../../app-context";
import type { UiAccountEntry } from "../../platform/feed/messages";
import type { AnyVnode, SentRequest } from "../../testing";
import {
  allText,
  renderDeep,
  attrsOf,
  classTokensOf,
  collectVnodes,
  createFormDefaults,
  createFormDefaultsWithMasterPassword,
  jsonResponse,
  sentRequest,
  retryPrefill,
  secondAccountEntry,
  settle,
  withMindsNative,
} from "../../testing";
import type { CreateFormDefaults } from "../../models/create";
import { webLogin } from "../../models/webLogin";
import { ErrorNotice } from "../components/ErrorDisplay";
import { DialogCloseButton } from "../components/Modal";
import type { CreatePageAttrs } from "./CreatePage";
import { CreatePage, createFormModal } from "./CreatePage";
import { ENABLE_SHARING_LABEL, SHARING_SENTENCE } from "./workspace/ShareTab";
import { SLOW_START_WARNING } from "./create/ComputeNotices";
import { PresetCards } from "./create/PresetCards";
import type { PresetName } from "./create/form-model";
import { CREATE_NO_RESPONSE } from "./create/form-model";

// The sign-in the page asks for when Imbue Cloud needs an account: the tests
// report its outcome through this stand-in rather than run the real flow.
vi.mock("../../models/webLogin", () => ({
  webLogin: {
    start: vi.fn(async () => {}),
    dismiss: vi.fn(),
    noteSignedIn: vi.fn(),
    state: "idle",
    email: "",
    isOpen: false,
  },
}));

/** The accounts store as the page reads it: which accounts are signed in on this install. */
interface AccountsForPage {
  hasAccounts: boolean;
  accounts: UiAccountEntry[];
  isSignedIn: (accountId: string) => boolean;
}

function noAccounts(): AccountsForPage {
  return { hasAccounts: false, accounts: [], isSignedIn: () => false };
}

/** Every page `loadedPage` built, torn down as the router would after each
 * test: a host-name check the page debounced would otherwise fire after the
 * real `m.redraw` is restored, which throws here, where there is no
 * `requestAnimationFrame` for it to schedule on. */
const loadedPages: m.Component<CreatePageAttrs>[] = [];

afterEach(() => {
  for (const page of loadedPages.splice(0)) (page.onremove as () => void).call(page);
  clearAppContextForTests();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  // The webLogin stand-in outlives each test; every test counts its calls from zero.
  vi.mocked(webLogin.start).mockClear();
});

function byId(root: unknown, id: string): AnyVnode | undefined {
  return collectVnodes(root).find((node) => attrsOf(node).id === id);
}

/** The window a page is loaded in, where it is not the one the defaults imply. */
interface WindowForPage {
  /** The window's account; by default the defaults' account, else the device. */
  accountId?: string;
  /** The route's query parameters, as a deep link carries them. */
  routeParams?: Record<string, string>;
}

/** The page (routed unless `attrs` say otherwise) with its defaults loaded. */
async function loadedPage(
  attrs: CreatePageAttrs = {},
  defaults: CreateFormDefaults = createFormDefaults(),
  accounts: AccountsForPage = noAccounts(),
  pageWindow: WindowForPage = {},
): Promise<{
  page: m.Component<CreatePageAttrs>;
  vnode: m.Vnode<CreatePageAttrs>;
  /** The accounts the shell was asked to take up, in order. */
  adoptedAccountIds: string[];
  /** Every URL fetched, the defaults load included. */
  requests: string[];
}> {
  // The page reads the window's account off the shell, the accounts store for
  // the sign-in gate, and the providers store for the add-connection owner
  // list; the shell stub takes an account up the way the real one does.
  const adoptedAccountIds: string[] = [];
  const shell = {
    accountId: pageWindow.accountId ?? defaults.account?.user_id ?? "local",
    adoptAccount: (accountId: string) => {
      adoptedAccountIds.push(accountId);
      shell.accountId = accountId;
    },
    isAccountSignedOut: () =>
      shell.accountId !== "local" && !accounts.isSignedIn(shell.accountId),
  };
  registerAppContext({
    stores: {
      accounts,
      providers: { connectionOwnerOptions: () => [] },
    },
    shell,
  } as unknown as AppContext);
  vi.spyOn(m, "redraw").mockImplementation(() => undefined);
  const routeParams = pageWindow.routeParams ?? {};
  vi.spyOn(m.route, "param").mockImplementation(((key?: string) =>
    key === undefined ? undefined : routeParams[key]) as typeof m.route.param);
  const requests: string[] = [];
  vi.stubGlobal("fetch", (url: string) => {
    requests.push(url);
    return Promise.resolve(jsonResponse(defaults));
  });
  const vnode = m(CreatePage, attrs) as m.Vnode<CreatePageAttrs>;
  const page = CreatePage(vnode);
  page.oninit?.call(page, vnode);
  loadedPages.push(page);
  await settle();
  return { page, vnode, adoptedAccountIds, requests };
}

describe("CreatePage", () => {
  it("opens on Imbue Cloud, and picking your own cloud opens the provider settings it needs", async () => {
    const { page, vnode } = await loadedPage();

    const simple = page.view.call(page, vnode);
    expect(classTokensOf(byId(simple, "advanced-view") as AnyVnode)).toContain("hidden");
    const cards = collectVnodes(simple).find((node) => node.tag === PresetCards) as AnyVnode;
    expect(attrsOf(cards).selectedPreset).toBe("remote");

    (attrsOf(cards).onSelect as (name: PresetName) => void)("own-cloud");
    const advanced = page.view.call(page, vnode);

    expect(classTokensOf(byId(advanced, "advanced-view") as AnyVnode)).not.toContain("hidden");
    expect(attrsOf(byId(advanced, "launch_mode") as AnyVnode).value).toBe("VULTR");
  });

  it("opens embedded on the caller's preset, with your own cloud's provider settings showing", async () => {
    const opened = async (initialPreset: PresetName, defaults?: CreateFormDefaults): Promise<AnyVnode[]> => {
      const { page, vnode } = await loadedPage({ mode: "embedded", initialPreset }, defaults);
      return collectVnodes(page.view.call(page, vnode));
    };
    const selectedPreset = (nodes: AnyVnode[]): unknown =>
      attrsOf(nodes.find((node) => node.tag === PresetCards) as AnyVnode).selectedPreset;

    const local = await opened("local");
    expect(selectedPreset(local)).toBe("local");
    expect(classTokensOf(byId(local, "advanced-view") as AnyVnode)).toContain("hidden");
    expect(attrsOf(byId(local, "launch_mode") as AnyVnode).value).toBe(createFormDefaults().local_launch_mode);

    const ownCloud = await opened("own-cloud");
    expect(selectedPreset(ownCloud)).toBe("own-cloud");
    expect(classTokensOf(byId(ownCloud, "advanced-view") as AnyVnode)).not.toContain("hidden");
    expect(attrsOf(byId(ownCloud, "launch_mode") as AnyVnode).value).toBe("VULTR");

    const withAccount = await opened(
      "own-cloud",
      createFormDefaults({
        cloud_accounts: [
          {
            name: "aws_acct",
            alias: "team aws",
            backend: "aws",
            region: "us-west-2",
            owner_user_id: "user-1",
            is_region_pinned: true,
          },
        ],
      }),
    );
    expect(attrsOf(byId(withAccount, "launch_mode") as AnyVnode).value).toBe("CONNECTION:aws_acct");
  });

  it("offers the share panel's own switch in the advanced view, on by default under an account", async () => {
    const { page, vnode } = await loadedPage();

    const simple = page.view.call(page, vnode);
    (attrsOf(byId(simple, "toggle-advanced") as AnyVnode).onclick as () => void)();
    const advanced = page.view.call(page, vnode);

    expect(classTokensOf(byId(advanced, "advanced-view") as AnyVnode)).not.toContain("hidden");
    const row = byId(advanced, "web-access-row");
    expect(row).toBeDefined();
    expect(allText(row)).toContain(ENABLE_SHARING_LABEL);
    expect(allText(row)).toContain(SHARING_SENTENCE);
    const control = byId(row, "enable_web_access") as AnyVnode;
    expect(attrsOf(control).role).toBe("switch");
    expect(attrsOf(control)["aria-checked"]).toBe("true");
    expect(attrsOf(control)["aria-label"]).toBe(ENABLE_SHARING_LABEL);
    expect(classTokensOf(control)).toContain("perm-switch");
    expect(allText(byId(row, "web-access-word"))).toBe("Yes");
    expect(byId(row, "web-access-account-error")).toBeUndefined();

    (attrsOf(control).onclick as () => void)();
    const thrown = byId(page.view.call(page, vnode), "web-access-row");

    expect(attrsOf(byId(thrown, "enable_web_access") as AnyVnode)["aria-checked"]).toBe("false");
    expect(allText(byId(thrown, "web-access-word"))).toBe("No");
  });
});

/** The compute select's own rows (the "add a connection" rows aside), as drawn. */
function computeOptions(
  view: unknown,
): { value: string; isDisabled: boolean }[] {
  return collectVnodes(byId(view, "launch_mode"))
    .filter((node) => node.tag === "option")
    .map((node) => ({
      value: String(attrsOf(node).value),
      isDisabled: attrsOf(node).disabled === true,
    }))
    .filter((option) => !option.value.startsWith("ADD:"));
}

/** Press Create: the form's submit, as Enter or the button sends it. */
function submit(
  page: m.Component<CreatePageAttrs>,
  vnode: m.Vnode<CreatePageAttrs>,
): void {
  const form = byId(page.view.call(page, vnode), "create-form") as AnyVnode;
  (attrsOf(form).onsubmit as (event: unknown) => void)({
    preventDefault: () => undefined,
  });
}

describe("CreatePage's refused create", () => {
  async function refusedBy(
    answer: () => Promise<Response>,
    defaults: CreateFormDefaults = createFormDefaults(),
  ): Promise<m.Vnode> {
    const { page, vnode } = await loadedPage({}, defaults);
    const simple = page.view.call(page, vnode);
    const cards = collectVnodes(simple).find((node) => node.tag === PresetCards) as AnyVnode;
    (attrsOf(cards).onSelect as (name: PresetName) => void)("local");
    vi.stubGlobal("fetch", answer);
    submit(page, vnode);
    await settle();
    return page.view.call(page, vnode) as m.Vnode;
  }

  it("draws a refusal that names a field under that field, not at the top", async () => {
    const view = await refusedBy(() =>
      Promise.resolve(jsonResponse({ error: "Repository URL is required.", field: "git_url" }, 400)),
    );

    expect(allText(renderDeep(byId(view, "git_url-error")))).toBe("Repository URL is required.");
    expect(collectVnodes(view).some((node) => node.tag === ErrorNotice)).toBe(false);
  });

  it("keeps a refusal naming a field the form has no row for at the top", async () => {
    const sentence = "The doorway is not offered on this environment.";
    const view = await refusedBy(() =>
      Promise.resolve(jsonResponse({ error: sentence, field: "use_doorway" }, 400)),
    );

    expect(byId(view, "use_doorway-error")).toBeUndefined();
    const notice = collectVnodes(view).find((node) => node.tag === ErrorNotice) as AnyVnode;
    expect(attrsOf(notice).error).toEqual({ message: sentence, details: "" });
  });

  it("keeps a refusal at the top when the field it names isn't on the form", async () => {
    const sentence = "Leave the password out -- Imbue Studio gives each workspace its own.";
    const view = await refusedBy(() =>
      Promise.resolve(jsonResponse({ error: sentence, field: "backup_api_key_env" }, 400)),
    );

    expect(byId(view, "backup_api_key_env-error")).toBeUndefined();
    const notice = collectVnodes(view).find((node) => node.tag === ErrorNotice) as AnyVnode;
    expect(attrsOf(notice).error).toEqual({ message: sentence, details: "" });
  });

  it("words a refusal that carries no sentence of its own with the fallback", async () => {
    const view = await refusedBy(() =>
      Promise.resolve(jsonResponse({ errors: [{ field: "git_url", message: "field required" }] }, 422)),
    );

    const notice = collectVnodes(view).find((node) => node.tag === ErrorNotice) as AnyVnode;
    expect((attrsOf(notice).error as { message: string }).message).toBe(
      "Couldn't create the workspace. Try again. If this persists, report a bug.",
    );
  });

  it("offers Restart Imbue Studio when the create got no answer", async () => {
    const retry = vi.fn();
    await withMindsNative({ retry }, async () => {
      const view = await refusedBy(() => Promise.reject(new TypeError("Failed to fetch")));
      const notice = collectVnodes(view).find((node) => node.tag === ErrorNotice) as AnyVnode;

      expect(attrsOf(notice).error).toEqual({ message: CREATE_NO_RESPONSE, details: "" });
      const actions = attrsOf(notice).actions as { label: string; onclick: () => void }[];
      expect(actions.map((action) => action.label)).toEqual(["Restart Imbue Studio"]);
      actions[0].onclick();
    });
    expect(retry).toHaveBeenCalledOnce();
  });

  it("offers Sign in when the create is refused for want of a signed-in account", async () => {
    const view = await refusedBy(() =>
      Promise.resolve(
        jsonResponse(
          { error: "This account isn't signed in any more. Sign in to it again, then try again.", field: "account_id" },
          400,
        ),
      ),
    );
    const notice = collectVnodes(view).find((node) => node.tag === ErrorNotice) as AnyVnode;
    const actions = attrsOf(notice).actions as { label: string; onclick: () => void }[];

    expect(actions.map((action) => action.label)).toEqual(["Sign in"]);
    actions[0].onclick();
    expect(webLogin.start).toHaveBeenCalledTimes(1);
  });

  it("asks for a restart, not the auth layer's words, when the create is refused for this window's lapsed login", async () => {
    const { page, vnode } = await loadedPage();
    const simple = page.view.call(page, vnode);
    const cards = collectVnodes(simple).find((node) => node.tag === PresetCards) as AnyVnode;
    (attrsOf(cards).onSelect as (name: PresetName) => void)("local");
    vi.stubGlobal("fetch", () => Promise.resolve(jsonResponse({ error: "Not authenticated" }, 401)));

    submit(page, vnode);
    await settle();

    const notice = collectVnodes(page.view.call(page, vnode)).find((node) => node.tag === ErrorNotice) as AnyVnode;
    expect(attrsOf(notice).error).toEqual({
      message: "Imbue Studio needs to restart to reconnect this window.",
      details: "",
    });
  });
});

describe("CreatePage's sign-in for Imbue Cloud", () => {
  const BOB = secondAccountEntry();

  it("offers no Imbue Cloud card on the device and opens on this computer instead", async () => {
    const { page, vnode, requests } = await loadedPage(
      {},
      createFormDefaults({ account: null }),
      noAccounts(),
    );
    expect(requests).toEqual(["/ui/api/create/form-defaults?account=local"]);

    const simple = page.view.call(page, vnode);
    const cards = collectVnodes(simple).find((node) => node.tag === PresetCards) as AnyVnode;
    expect(attrsOf(cards).isRemoteOffered).toBe(false);
    // The form cannot open on the selection it does not show.
    expect(attrsOf(cards).selectedPreset).toBe("local");
    expect(webLogin.start).not.toHaveBeenCalled();
  });

  it("offers no Imbue Cloud in the compute select on the device either", async () => {
    const { page, vnode } = await loadedPage(
      {},
      createFormDefaults({ account: null }),
      noAccounts(),
    );

    const view = page.view.call(page, vnode);

    expect(computeOptions(view).map((option) => option.value)).not.toContain(
      "IMBUE_CLOUD",
    );
    expect(attrsOf(byId(view, "launch_mode") as AnyVnode).value).toBe(
      createFormDefaults().local_launch_mode,
    );
    expect(byId(view, "launch-mode-account-error")).toBeUndefined();
  });

  it("opens a deep link in the device's window on this computer, on no card", async () => {
    const { page, vnode } = await loadedPage(
      {},
      createFormDefaults({ account: null }),
      noAccounts(),
      {
        routeParams: { branch: "v1.4.0-77315" },
      },
    );

    const view = page.view.call(page, vnode);

    expect(attrsOf(byId(view, "launch_mode") as AnyVnode).value).toBe(
      createFormDefaults().local_launch_mode,
    );
    const cards = collectVnodes(view).find(
      (node) => node.tag === PresetCards,
    ) as AnyVnode;
    expect(attrsOf(cards).selectedPreset).toBeNull();
    expect(
      classTokensOf(byId(view, "advanced-view") as AnyVnode),
    ).not.toContain("hidden");
  });

  it("keeps Imbue Cloud on offer in a signed-out account's window, where Create asks for the sign-in", async () => {
    const { page, vnode, requests } = await loadedPage(
      {},
      createFormDefaults({ account: null }),
      noAccounts(),
      {
        accountId: BOB.user_id,
      },
    );
    expect(requests).toEqual([
      `/ui/api/create/form-defaults?account=${BOB.user_id}`,
    ]);

    const view = page.view.call(page, vnode);

    const cards = collectVnodes(view).find(
      (node) => node.tag === PresetCards,
    ) as AnyVnode;
    expect(attrsOf(cards).isRemoteOffered).toBe(true);
    expect(attrsOf(cards).selectedPreset).toBe("remote");
    // Unusable until the account signs in, but shown, with what Create will do about it.
    expect(
      computeOptions(view).find((option) => option.value === "IMBUE_CLOUD"),
    ).toEqual({
      value: "IMBUE_CLOUD",
      isDisabled: true,
    });
    expect(attrsOf(byId(view, "launch_mode") as AnyVnode).value).toBe(
      "IMBUE_CLOUD",
    );
    expect(allText(byId(view, "launch-mode-account-error"))).toBe(
      "Imbue Cloud needs a signed-in account; Create will ask you to sign in.",
    );

    submit(page, vnode);

    expect(webLogin.start).toHaveBeenCalledTimes(1);
  });

  it("asks for a sign-in when Imbue Cloud is submitted without an account, then takes up the one that lands", async () => {
    // The device's window offers no Imbue Cloud to select, and the sign-in
    // gate's entry points there are outside this form's own controls (the
    // template stepper, the create's refusal for want of an account), so the
    // gate is exercised with the selection restored by hand.
    const accounts = noAccounts();
    const { page, vnode, adoptedAccountIds, requests } = await loadedPage(
      {},
      createFormDefaults({ account: null }),
      accounts,
    );
    const simple = page.view.call(page, vnode);
    const cards = collectVnodes(simple).find((node) => node.tag === PresetCards) as AnyVnode;
    (attrsOf(cards).onSelect as (name: PresetName) => void)("remote");

    submit(page, vnode);

    expect(webLogin.start).toHaveBeenCalledTimes(1);
    expect(adoptedAccountIds).toEqual([]);

    // Bob signs in: the accounts frame lists him and the flow reports done.
    accounts.hasAccounts = true;
    accounts.accounts = [BOB];
    accounts.isSignedIn = (accountId) => accountId === BOB.user_id;
    Object.assign(webLogin, { state: "done" });
    try {
      (page.onupdate as () => void).call(page);
    } finally {
      Object.assign(webLogin, { state: "idle" });
    }

    expect(adoptedAccountIds).toEqual([BOB.user_id]);
    expect(requests).toEqual([
      "/ui/api/create/form-defaults?account=local",
      `/ui/api/create/form-defaults?account=${BOB.user_id}`,
    ]);
  });

  it("posts an Imbue Cloud create at once, asking nothing about the account's email first", async () => {
    const { page, vnode } = await loadedPage();
    const routeSet = vi.spyOn(m.route, "set").mockImplementation(() => undefined);
    const requests: string[] = [];
    vi.stubGlobal("fetch", (url: string) => {
      requests.push(url);
      return Promise.resolve(jsonResponse({ operation_id: "op-1" }, 202));
    });

    submit(page, vnode);
    await settle();

    expect(requests).toEqual(["/api/v1/workspaces"]);
    expect(routeSet).toHaveBeenCalledWith("/creating/op-1");
  });

  it("moves a retried Imbue Cloud attempt to this computer for Run on this computer, keeping its repository and name", async () => {
    const prefill = retryPrefill();
    const { page, vnode } = await loadedPage(
      { retryId: "create-attempt-w", initialPreset: "local", isImbueCloudRefused: true },
      createFormDefaults({ prefill }),
    );

    const view = page.view.call(page, vnode);

    expect(classTokensOf(byId(view, "advanced-view") as AnyVnode)).not.toContain("hidden");
    expect(attrsOf(byId(view, "launch_mode") as AnyVnode).value).toBe("DOCKER");
    expect(attrsOf(byId(view, "backup_provider") as AnyVnode).value).toBe("CONFIGURE_LATER");
    expect(attrsOf(byId(view, "enable_web_access") as AnyVnode)["aria-checked"]).toBe("false");
    expect(attrsOf(byId(view, "git_url") as AnyVnode).value).toBe(prefill.git_url);
    expect(attrsOf(byId(view, "branch") as AnyVnode).value).toBe(prefill.branch);
    expect(attrsOf(byId(view, "host_name") as AnyVnode).value).toBe(prefill.host_name);
  });

  it("names the app a retried attempt installs, which the form has no field for", async () => {
    const withApp = await loadedPage(
      { retryId: "create-attempt-w" },
      createFormDefaults({
        prefill: retryPrefill({ app_git_url: "https://github.com/example/todo-app-55120", app_branch: "v1.4.0" }),
      }),
    );
    const withoutApp = await loadedPage({ retryId: "create-attempt-x" }, createFormDefaults({ prefill: retryPrefill() }));

    const note = byId(withApp.page.view.call(withApp.page, withApp.vnode), "create-app-note") as AnyVnode;

    expect(allText(note)).toBe("The app example/todo-app-55120 is installed once the workspace is ready.");
    expect(byId(withoutApp.page.view.call(withoutApp.page, withoutApp.vnode), "create-app-note")).toBeUndefined();
  });
});

describe("CreatePage's master password question", () => {
  const DECLINE_PATH = "/ui/api/accounts/user-1/master-password/decline-local-backups";
  const SET_PATH = "/ui/api/accounts/user-1/master-password/set";
  const CREATE_PATH = "/api/v1/workspaces";

  /** The page on its run-on-this-computer preset, with every request after the defaults recorded and answered
   * by `answer` (a create is accepted, and everything else done, unless it says otherwise). */
  async function localForm(
    defaults: CreateFormDefaults,
    answer: (sent: SentRequest) => Response | null = () => null,
  ): Promise<{
    page: m.Component<CreatePageAttrs>;
    vnode: m.Vnode<CreatePageAttrs>;
    sent: SentRequest[];
    routeSet: ReturnType<typeof vi.spyOn>;
  }> {
    const { page, vnode } = await loadedPage({}, defaults);
    const cards = collectVnodes(page.view.call(page, vnode)).find((node) => node.tag === PresetCards) as AnyVnode;
    (attrsOf(cards).onSelect as (name: PresetName) => void)("local");
    const sent: SentRequest[] = [];
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      const request = sentRequest(url, init);
      sent.push(request);
      const answered = answer(request);
      if (answered !== null) return Promise.resolve(answered);
      if (url === CREATE_PATH) return Promise.resolve(jsonResponse({ operation_id: "op-1" }, 202));
      if (url === DECLINE_PATH) return Promise.resolve(new Response(null, { status: 204 }));
      return Promise.resolve(jsonResponse({ state: "SET", removal_blockers: [] }));
    });
    const routeSet = vi.spyOn(m.route, "set").mockImplementation(() => undefined);
    return { page, vnode, sent, routeSet };
  }

  /** The dialog as drawn, or undefined while the question is not being asked. */
  function dialogOf(page: m.Component<CreatePageAttrs>, vnode: m.Vnode<CreatePageAttrs>): AnyVnode | undefined {
    return byId(renderDeep(page.view.call(page, vnode)), "backups-question-dialog");
  }

  function typeIntoDialog(dialog: AnyVnode, password: string, confirmation: string): void {
    (attrsOf(byId(dialog, "backups-question-password") as AnyVnode).oninput as (event: unknown) => void)({
      target: { value: password },
    });
    (attrsOf(byId(dialog, "backups-question-confirm") as AnyVnode).oninput as (event: unknown) => void)({
      target: { value: confirmation },
    });
  }

  /** Submit the dialog's form, as Enter in one of its fields and a press of its submit button both do. */
  function submitDialog(dialog: AnyVnode): void {
    (attrsOf(byId(dialog, "backups-question-form") as AnyVnode).onsubmit as (event: unknown) => void)({
      preventDefault: () => undefined,
    });
  }

  it("asks before a create on this computer with backups under an account with no master password", async () => {
    const { page, vnode, sent } = await localForm(createFormDefaultsWithMasterPassword(false, false));
    expect(dialogOf(page, vnode)).toBeUndefined();

    submit(page, vnode);
    await settle();

    const dialog = dialogOf(page, vnode) as AnyVnode;
    expect(allText(dialog)).toContain(
      "Without a master password, this workspace's backups can only be restored from this computer.",
    );
    expect(sent).toEqual([]);
    // A form of its own, beside the create form and not inside it: Enter in a field sets the password.
    const form = byId(dialog, "backups-question-form") as AnyVnode;
    expect(form.tag).toBe("form");
    expect(byId(byId(renderDeep(page.view.call(page, vnode)), "create-form"), "backups-question-form")).toBeUndefined();
    expect(attrsOf(byId(form, "backups-question-set") as AnyVnode).type).toBe("submit");
    expect(attrsOf(byId(form, "backups-question-decline") as AnyVnode).type).toBe("button");
    expect(allText(byId(form, "backups-question-set"))).toBe("Set a master password");
    expect(allText(byId(form, "backups-question-decline"))).toBe("Not now");
  });

  it("records Not now for the account, then goes on with the create", async () => {
    const { page, vnode, sent, routeSet } = await localForm(createFormDefaultsWithMasterPassword(false, false));
    submit(page, vnode);

    (attrsOf(byId(dialogOf(page, vnode), "backups-question-decline") as AnyVnode).onclick as () => void)();
    await settle();

    expect(sent.map((request) => `${request.method} ${request.url}`)).toEqual([
      `POST ${DECLINE_PATH}`,
      `POST ${CREATE_PATH}`,
    ]);
    expect(sent[1].body).toMatchObject({ launch_mode: "DOCKER", backup_provider: "IMBUE_CLOUD", account_id: "user-1" });
    expect(routeSet).toHaveBeenCalledWith("/creating/op-1");
    expect(dialogOf(page, vnode)).toBeUndefined();
  });

  it("sets the master password typed twice, exactly as typed, then goes on with the create", async () => {
    const { page, vnode, sent, routeSet } = await localForm(createFormDefaultsWithMasterPassword(false, false));
    submit(page, vnode);
    const dialog = dialogOf(page, vnode) as AnyVnode;

    typeIntoDialog(dialog, " correct horse ", " correct horse ");
    submitDialog(dialog);
    await settle();

    expect(sent.map((request) => `${request.method} ${request.url}`)).toEqual([
      `POST ${SET_PATH}`,
      `POST ${CREATE_PATH}`,
    ]);
    expect(sent[0].body).toEqual({ password: " correct horse " });
    expect(routeSet).toHaveBeenCalledWith("/creating/op-1");
    expect(dialogOf(page, vnode)).toBeUndefined();
  });

  it("sends nothing while the two fields differ, and says so in the dialog", async () => {
    const { page, vnode, sent } = await localForm(createFormDefaultsWithMasterPassword(false, false));
    submit(page, vnode);
    const dialog = dialogOf(page, vnode) as AnyVnode;

    typeIntoDialog(dialog, "correct horse", "correct house");
    submitDialog(dialog);
    await settle();

    expect(sent).toEqual([]);
    expect(allText(byId(dialogOf(page, vnode), "backups-question-error"))).toBe(
      "The two passwords don't match. Type the same one in both fields.",
    );
  });

  it("shows a refused set's sentence in the dialog and creates nothing", async () => {
    const { page, vnode, sent, routeSet } = await localForm(createFormDefaultsWithMasterPassword(false, false), (request) =>
      request.url === SET_PATH
        ? jsonResponse(
            { refusal: "PASSWORD_TOO_SHORT", error: "A master password has at least 8 characters", removal_blockers: [] },
            400,
          )
        : null,
    );
    submit(page, vnode);
    const dialog = dialogOf(page, vnode) as AnyVnode;

    typeIntoDialog(dialog, "short", "short");
    submitDialog(dialog);
    await settle();

    const refused = dialogOf(page, vnode) as AnyVnode;
    expect(attrsOf(byId(refused, "backups-question-error") as AnyVnode).role).toBe("alert");
    expect(allText(byId(refused, "backups-question-error"))).toBe("A master password has at least 8 characters");
    expect(sent.map((request) => request.url)).toEqual([SET_PATH]);
    expect(routeSet).not.toHaveBeenCalled();
    // What was typed is kept for another try.
    expect(attrsOf(byId(refused, "backups-question-password") as AnyVnode).value).toBe("short");
  });

  it("says that the answer could not be saved, and creates nothing", async () => {
    const { page, vnode, sent, routeSet } = await localForm(createFormDefaultsWithMasterPassword(false, false), (request) =>
      request.url === DECLINE_PATH ? jsonResponse({ error: "Could not save the answer: disk full" }, 500) : null,
    );
    submit(page, vnode);

    (attrsOf(byId(dialogOf(page, vnode), "backups-question-decline") as AnyVnode).onclick as () => void)();
    await settle();

    expect(allText(byId(dialogOf(page, vnode), "backups-question-error"))).toBe(
      "Couldn't save your answer. Try again. If this persists, report a bug.",
    );
    expect(sent.map((request) => request.url)).toEqual([DECLINE_PATH]);
    expect(routeSet).not.toHaveBeenCalled();
  });

  it("creates nothing when the dialog is put away, and asks again at the next Create", async () => {
    const { page, vnode, sent } = await localForm(createFormDefaultsWithMasterPassword(false, false));
    submit(page, vnode);
    const closeInDialog = collectVnodes(dialogOf(page, vnode)).find(
      (node) => attrsOf(node)["aria-label"] === "Close",
    ) as AnyVnode;

    (attrsOf(closeInDialog).onclick as () => void)();
    await settle();

    expect(dialogOf(page, vnode)).toBeUndefined();
    expect(sent).toEqual([]);

    submit(page, vnode);
    expect(dialogOf(page, vnode)).toBeDefined();
  });

  it("asks only once in the form: a create refused after Not now is sent again without the question", async () => {
    let createCount = 0;
    const { page, vnode, sent } = await localForm(createFormDefaultsWithMasterPassword(false, false), (request) => {
      if (request.url !== CREATE_PATH) return null;
      createCount += 1;
      return createCount === 1 ? jsonResponse({ error: "That name is taken.", field: "host_name" }, 409) : null;
    });
    submit(page, vnode);
    (attrsOf(byId(dialogOf(page, vnode), "backups-question-decline") as AnyVnode).onclick as () => void)();
    await settle();
    expect(dialogOf(page, vnode)).toBeUndefined();

    submit(page, vnode);
    await settle();

    expect(dialogOf(page, vnode)).toBeUndefined();
    expect(sent.map((request) => request.url)).toEqual([DECLINE_PATH, CREATE_PATH, CREATE_PATH]);
  });

  it.each([
    ["the account answered Not now on this computer before", createFormDefaultsWithMasterPassword(false, true)],
    ["the account has a master password", createFormDefaultsWithMasterPassword(true, false)],
    ["the platform says nothing of the account's master password", createFormDefaults()],
  ])("asks nothing when %s", async (_why, defaults) => {
    const { page, vnode, sent, routeSet } = await localForm(defaults);

    submit(page, vnode);
    await settle();

    expect(dialogOf(page, vnode)).toBeUndefined();
    expect(sent.map((request) => request.url)).toEqual([CREATE_PATH]);
    expect(routeSet).toHaveBeenCalledWith("/creating/op-1");
  });

  it("asks nothing of a create on Imbue Cloud, or of one with backups off", async () => {
    const onCloud = await loadedPage({}, createFormDefaultsWithMasterPassword(false, false));
    vi.stubGlobal("fetch", () => Promise.resolve(jsonResponse({ operation_id: "op-1" }, 202)));
    vi.spyOn(m.route, "set").mockImplementation(() => undefined);
    submit(onCloud.page, onCloud.vnode);
    await settle();
    expect(dialogOf(onCloud.page, onCloud.vnode)).toBeUndefined();

    const withoutBackups = await localForm(createFormDefaultsWithMasterPassword(false, false));
    const select = byId(withoutBackups.page.view.call(withoutBackups.page, withoutBackups.vnode), "backup_provider");
    (attrsOf(select as AnyVnode).onchange as (event: unknown) => void)({ target: { value: "CONFIGURE_LATER" } });
    submit(withoutBackups.page, withoutBackups.vnode);
    await settle();

    expect(dialogOf(withoutBackups.page, withoutBackups.vnode)).toBeUndefined();
    expect(withoutBackups.sent.map((request) => request.url)).toEqual([CREATE_PATH]);
  });

  it("asks when the backend says the account has yet to answer, whatever the form last read", async () => {
    let createCount = 0;
    const { page, vnode, sent, routeSet } = await localForm(createFormDefaultsWithMasterPassword(true, false), (request) => {
      if (request.url !== CREATE_PATH) return null;
      createCount += 1;
      return createCount === 1
        ? jsonResponse({ error: "A sentence written for an agent.", code: "master_password_required" }, 409)
        : null;
    });

    submit(page, vnode);
    await settle();

    const dialog = dialogOf(page, vnode) as AnyVnode;
    expect(dialog).toBeDefined();
    // The agent's sentence is not the form's to show: the dialog asks in its own words.
    expect(collectVnodes(page.view.call(page, vnode)).some((node) => node.tag === ErrorNotice)).toBe(false);

    (attrsOf(byId(dialog, "backups-question-decline") as AnyVnode).onclick as () => void)();
    await settle();

    expect(sent.map((request) => request.url)).toEqual([CREATE_PATH, DECLINE_PATH, CREATE_PATH]);
    expect(routeSet).toHaveBeenCalledWith("/creating/op-1");
  });
});

describe("CreatePage's hold on storage of the user's own", () => {
  const HELD_SENTENCE =
    "Storage of your own needs a master password, so that only you hold its keys. " +
    "Set one under Settings > Account.";

  function pickPreset(page: m.Component<CreatePageAttrs>, vnode: m.Vnode<CreatePageAttrs>, name: PresetName): void {
    const cards = collectVnodes(page.view.call(page, vnode)).find((node) => node.tag === PresetCards) as AnyVnode;
    (attrsOf(cards).onSelect as (name: PresetName) => void)(name);
  }

  /** How the page draws "My own storage" among the backup providers, and the sentence under them. */
  function ownStorageChoice(
    page: m.Component<CreatePageAttrs>,
    vnode: m.Vnode<CreatePageAttrs>,
  ): { isDisabled: unknown; sentence: string | null } {
    const view = page.view.call(page, vnode);
    const option = collectVnodes(byId(view, "backup_provider")).find(
      (node) => node.tag === "option" && attrsOf(node).value === "API_KEY",
    ) as AnyVnode;
    const sentence = byId(view, "backup-provider-master-password-needed");
    return { isDisabled: attrsOf(option).disabled, sentence: sentence === undefined ? null : allText(sentence) };
  }

  it("draws storage of the user's own disabled, and says why, only for Imbue Cloud under an account with no master password", async () => {
    const unprotected = await loadedPage({}, createFormDefaultsWithMasterPassword(false, true));
    expect(ownStorageChoice(unprotected.page, unprotected.vnode)).toEqual({ isDisabled: true, sentence: HELD_SENTENCE });

    pickPreset(unprotected.page, unprotected.vnode, "local");
    expect(ownStorageChoice(unprotected.page, unprotected.vnode)).toEqual({ isDisabled: false, sentence: null });

    const protectedAccount = await loadedPage({}, createFormDefaultsWithMasterPassword(true, false));
    expect(ownStorageChoice(protectedAccount.page, protectedAccount.vnode)).toEqual({
      isDisabled: false,
      sentence: null,
    });
  });

  it("refuses a create that was moved to Imbue Cloud after storage of the user's own was picked, and opens the view that holds the choice", async () => {
    const { page, vnode } = await loadedPage({}, createFormDefaultsWithMasterPassword(false, true));
    pickPreset(page, vnode, "local");
    const picking = page.view.call(page, vnode);
    (attrsOf(byId(picking, "backup_provider") as AnyVnode).onchange as (event: unknown) => void)({
      target: { value: "API_KEY" },
    });
    pickPreset(page, vnode, "remote");
    const sent: string[] = [];
    vi.stubGlobal("fetch", (url: string) => {
      sent.push(url);
      return Promise.resolve(jsonResponse({ operation_id: "op-1" }, 202));
    });
    expect(classTokensOf(byId(page.view.call(page, vnode), "advanced-view") as AnyVnode)).toContain("hidden");

    submit(page, vnode);
    await settle();

    const refused = page.view.call(page, vnode);
    expect(sent).toEqual([]);
    const notice = collectVnodes(refused).find((node) => node.tag === ErrorNotice) as AnyVnode;
    expect(attrsOf(notice).error).toEqual({ message: HELD_SENTENCE, details: "" });
    expect(classTokensOf(byId(refused, "advanced-view") as AnyVnode)).not.toContain("hidden");
    expect(attrsOf(byId(refused, "backup_provider") as AnyVnode).extra).toContain("ring-important");
  });
});

describe("CreatePage opened to retry after a sign-in", () => {
  it("creates on its own once a retry's prefill is in place, when asked to", async () => {
    const defaults = createFormDefaults({
      selected_launch_mode: "LIMA",
      prefill: retryPrefill({ launch_mode: "LIMA", docker_runtime: "", backup_provider: "CONFIGURE_LATER" }),
    });
    const { requests } = await loadedPage({ mode: "embedded", retryId: "create-attempt-1", isCreatedOnOpen: true }, defaults);

    expect(requests.slice(1)).toEqual(["/api/v1/workspaces"]);
  });
});

describe("createFormModal", () => {
  it("carries a close control wired to the host, so the backdrop is not the only way out", () => {
    let closes = 0;
    const modal = createFormModal({
      key: "the-modal",
      id: "the-modal",
      onClose: () => {
        closes += 1;
      },
    });
    const closeButton = collectVnodes(modal).find((vnode) => vnode.tag === DialogCloseButton);
    expect(closeButton).toBeDefined();
    if (closeButton === undefined) return;
    (attrsOf(closeButton).onClose as () => void)();
    expect(closes).toBe(1);
  });
});

describe("CreatePage's notices", () => {
  it("warns that the workspace will be slow to start on any compute but Imbue Cloud", async () => {
    const { page, vnode } = await loadedPage();

    const remote = page.view.call(page, vnode);
    expect(byId(remote, "slow-start-notice")).toBeUndefined();

    const cards = collectVnodes(remote).find((node) => node.tag === PresetCards) as AnyVnode;
    (attrsOf(cards).onSelect as (name: PresetName) => void)("local");
    const local = page.view.call(page, vnode);

    const notice = byId(local, "slow-start-notice");
    expect(notice).toBeDefined();
    expect(allText(notice)).toBe(SLOW_START_WARNING);
    // Shown beside the Create button, so the simple view carries it too.
    expect(classTokensOf(byId(local, "advanced-view") as AnyVnode)).toContain("hidden");
  });
});
