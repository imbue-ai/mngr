import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests, getAppContext, registerAppContext } from "../../app-context";
import { createEmptyStores } from "../../models/boot";
import { ShellState } from "../shell/shell-state";
import type { AnyVnode } from "../../testing";
import {
  accountsMessage,
  allText,
  attrsOf,
  collectVnodes,
  createFormDefaults,
  createFormDefaultsWithMasterPassword,
  jsonResponse,
  secondAccountEntry,
  required,
  settle,
  sharedWorkspaceEntry,
  workspacesMessage,
} from "../../testing";
import type {
  CloudAccountOption,
  CreateFormDefaults,
} from "../../models/create";
import type { BackupsQuestionModel } from "../../models/masterPassword";
import { CreateTemplatePage } from "./CreateTemplatePage";
import { SLOW_START_WARNING } from "./create/ComputeNotices";
import { BackupsQuestionDialog } from "../components/BackupsQuestionDialog";
import { ButtonSubmit } from "../components/Button";
import { PresetCards } from "./create/PresetCards";
import type { PresetName } from "./create/form-model";

afterEach(() => {
  clearAppContextForTests();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const ROUTE: Record<string, string> = { git_url: "https://github.com/example/template.git", start: "create" };

/** A connection the default test account (user-1) owns. */
const TEAM_AWS_CONNECTION: CloudAccountOption = {
  name: "aws_acct",
  alias: "team aws",
  backend: "aws",
  region: "us-west-2",
  owner_user_id: "user-1",
  is_region_pinned: true,
};

/** The full page, already on "Where should it run?" (or on the `start` the route names), rendered afresh as vnodes on each call. */
async function pageOnWhereToRun(
  defaults: CreateFormDefaults,
  route: Record<string, string> = ROUTE,
): Promise<() => AnyVnode[]> {
  // The page reads the window's account off the shell for the defaults it fetches.
  const stores = createEmptyStores();
  const shell = new ShellState(stores);
  shell.accountId = defaults.account?.user_id ?? "local";
  registerAppContext({ stores, shell });
  vi.spyOn(m, "redraw").mockImplementation(() => undefined);
  vi.spyOn(m.route, "param").mockImplementation(((key?: string) =>
    key === undefined ? undefined : route[key]) as typeof m.route.param);
  vi.stubGlobal("fetch", () => Promise.resolve(jsonResponse(defaults)));
  // Opening the advanced panel pins the page's centered column, which is not mounted here.
  vi.stubGlobal("document", { getElementById: () => null });
  const vnode = m(CreateTemplatePage) as m.Vnode;
  const page = CreateTemplatePage(vnode);
  page.oninit?.call(page, vnode);
  await settle();
  return () => collectVnodes(page.view.call(page, vnode));
}

function pick(nodes: AnyVnode[], name: PresetName): void {
  const cards = nodes.find((node) => node.tag === PresetCards) as AnyVnode;
  (attrsOf(cards).onSelect as (preset: PresetName) => void)(name);
}

function computeSelect(nodes: AnyVnode[]): AnyVnode | undefined {
  return nodes.find((node) => attrsOf(node).id === "insp-launch-mode");
}

/** The values of the compute select's rows, as drawn. */
function computeOptionValues(select: AnyVnode): unknown[] {
  return collectVnodes(select)
    .filter((node) => node.tag === "option")
    .map((node) => attrsOf(node).value);
}

function trustCheckbox(nodes: AnyVnode[]): AnyVnode {
  return nodes.find((node) => attrsOf(node).type === "checkbox") as AnyVnode;
}

/** Tick "I trust this Template" and submit the confirm step's form. */
function trustAndCreate(render: () => AnyVnode[]): void {
  (attrsOf(trustCheckbox(render())).onchange as (event: unknown) => void)({
    target: { checked: true },
  });
  const form = render().find((node) => node.tag === "form") as AnyVnode;
  (attrsOf(form).onsubmit as (event: unknown) => void)({
    preventDefault: () => undefined,
  });
}

describe("CreateTemplatePage", () => {
  it("opens the advanced panel on the first connection on offer when your own cloud is picked", async () => {
    const render = await pageOnWhereToRun(createFormDefaults({ cloud_accounts: [TEAM_AWS_CONNECTION] }));

    pick(render(), "own-cloud");
    const nodes = render();

    const select = computeSelect(nodes) as AnyVnode;
    expect(attrsOf(select).value).toBe("CONNECTION:aws_acct");
    expect(allText(select)).toContain("team aws (AWS)");
    expect(computeOptionValues(select)).toContain("IMBUE_CLOUD");
    expect(allText(nodes)).toContain("Your own cloud");
  });

  it("offers only the account's own workspaces to add the template to, never one shared with it", async () => {
    const message = workspacesMessage();
    const view = await pageOnWhereToRun(createFormDefaults(), { ...ROUTE, start: "add" });
    getAppContext().stores.workspaces.applyWorkspacesMessage({
      ...message,
      workspaces: [...message.workspaces, sharedWorkspaceEntry()],
    });
    // Copying the message is what advances to the workspace picker, a second later.
    vi.useFakeTimers();
    try {
      const copy = view().find((node) => allText(node) === "Copy" && typeof attrsOf(node).onclick === "function");
      (attrsOf(required(copy)).onclick as () => void)();
      vi.advanceTimersByTime(1000);
    } finally {
      vi.useRealTimers();
    }

    const text = allText(view());

    expect(text).toContain("Select a workspace");
    expect(text).toContain("alpha");
    expect(text).not.toContain("Beta");
  });

  it("offers only the device's compute when the window has no account", async () => {
    const render = await pageOnWhereToRun(
      createFormDefaults({
        account: null,
        cloud_accounts: [TEAM_AWS_CONNECTION],
      }),
    );
    pick(render(), "own-cloud");

    const select = computeSelect(render()) as AnyVnode;
    // An account's connection is not on offer on the device: the own-cloud preset falls to Vultr.
    expect(attrsOf(select).value).toBe("VULTR");
    expect(allText(select)).not.toContain("team aws");
    // Nor is Imbue Cloud, whose card the device's window does not show either.
    expect(computeOptionValues(select)).toEqual(["LIMA", "DOCKER"]);
  });

  it("keeps the advanced panel closed when Imbue Cloud is picked", async () => {
    const render = await pageOnWhereToRun(createFormDefaults());

    pick(render(), "remote");
    const nodes = render();

    expect(computeSelect(nodes)).toBeUndefined();
    expect(allText(nodes)).toContain("Imbue Cloud");
  });

  it("warns that the workspace will be slow to start on any compute but Imbue Cloud", async () => {
    const remote = await pageOnWhereToRun(createFormDefaults());
    pick(remote(), "remote");
    expect(remote().find((node) => attrsOf(node).id === "insp-slow-start-notice")).toBeUndefined();

    const local = await pageOnWhereToRun(createFormDefaults());
    pick(local(), "local");
    const notice = local().find((node) => attrsOf(node).id === "insp-slow-start-notice");
    expect(notice).toBeDefined();
    expect(allText(notice)).toBe(SLOW_START_WARNING);
  });
});

describe("CreateTemplatePage's sign-in for Imbue Cloud", () => {
  const BOB = secondAccountEntry();
  const BOB_OPTION = {
    user_id: BOB.user_id,
    email: BOB.email,
    state: "SIGNED_IN" as const,
    is_connection_owner_eligible: true,
  };

  /**
   * Press the stepper's Create on Imbue Cloud in a device window with Bob
   * signed in on the install. `isCreateAnswered` false leaves the create's
   * POST in flight.
   */
  async function submitOnImbueCloud(isCreateAnswered = true) {
    // The window is the device's, with Bob signed in on the install: the
    // stepper's Create must not send the user to the accounts page they are
    // already listed on, but take Bob up into the window and create.
    const stores = createEmptyStores();
    const shell = new ShellState(stores);
    shell.accountId = "local";
    stores.accounts.applyAccountsMessage(accountsMessage([BOB]));
    registerAppContext({ stores, shell });
    vi.spyOn(m, "redraw").mockImplementation(() => undefined);
    vi.spyOn(m.route, "param").mockImplementation(((key?: string) =>
      key === undefined ? undefined : ROUTE[key]) as typeof m.route.param);
    vi.spyOn(m.route, "get").mockReturnValue("/account/local/create/template");
    const routeSet = vi
      .spyOn(m.route, "set")
      .mockImplementation(() => undefined);
    vi.stubGlobal("document", { getElementById: () => null });
    vi.stubGlobal("window", { history: { replaceState: () => undefined } });
    const requests: [string, RequestInit | undefined][] = [];
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      requests.push([url, init]);
      if (url === "/api/v1/workspaces")
        return isCreateAnswered
          ? Promise.resolve(jsonResponse({ operation_id: "op-1" }, 202))
          : new Promise(() => undefined);
      const account = url.endsWith(`account=${BOB.user_id}`)
        ? BOB_OPTION
        : null;
      return Promise.resolve(jsonResponse(createFormDefaults({ account })));
    });
    const vnode = m(CreateTemplatePage) as m.Vnode;
    const page = CreateTemplatePage(vnode);
    page.oninit?.call(page, vnode);
    await settle();
    const render = (): AnyVnode[] => collectVnodes(page.view.call(page, vnode));

    pick(render(), "remote");
    trustAndCreate(render);
    await settle();
    return { shell, requests, routeSet, render, page };
  }

  function earlierStepHeading(nodes: AnyVnode[]): AnyVnode {
    return nodes.find((node) => node.tag === "h2" && attrsOf(node).onclick !== undefined) as AnyVnode;
  }

  it("takes up the account signed in here when a device window creates on Imbue Cloud, then posts the create under it", async () => {
    const { shell, requests, routeSet } = await submitOnImbueCloud();

    expect(shell.accountId).toBe(BOB.user_id);
    expect(requests.map(([url]) => url)).toEqual([
      "/ui/api/create/form-defaults?account=local",
      `/ui/api/create/form-defaults?account=${BOB.user_id}`,
      "/api/v1/workspaces",
    ]);
    const createInit = requests[2]?.[1] as RequestInit;
    expect(JSON.parse(String(createInit.body))).toMatchObject({
      account_id: BOB.user_id,
      launch_mode: "IMBUE_CLOUD",
    });
    expect(routeSet).toHaveBeenCalledWith("/creating/op-1");
  });

  it("stays on the step while the create is being posted", async () => {
    const { render } = await submitOnImbueCloud(false);

    (attrsOf(earlierStepHeading(render())).onclick as () => void)();

    expect(attrsOf(render().find((node) => node.tag === ButtonSubmit) as AnyVnode).disabled).toBe(true);
  });
});

describe("CreateTemplatePage's master password question", () => {
  const DECLINE_PATH = "/ui/api/accounts/user-1/master-password/decline-local-backups";
  const CREATE_PATH = "/api/v1/workspaces";

  /**
   * The stepper on "this computer", with every request after the defaults
   * recorded. A create is answered by `answerCreate`, which is given how many
   * creates came before it, and accepted when that answers null.
   */
  async function stepperOnThisComputer(
    defaults: CreateFormDefaults,
    answerCreate: (earlierCreateCount: number) => Response | null = () => null,
  ) {
    const render = await pageOnWhereToRun(defaults);
    pick(render(), "local");
    const sent: string[] = [];
    let createCount = 0;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      sent.push(`${init?.method ?? "GET"} ${url}`);
      if (url !== CREATE_PATH) return Promise.resolve(new Response(null, { status: 204 }));
      const answered = answerCreate(createCount);
      createCount += 1;
      return Promise.resolve(answered ?? jsonResponse({ operation_id: "op-1" }, 202));
    });
    const routeSet = vi.spyOn(m.route, "set").mockImplementation(() => undefined);
    const question = (): BackupsQuestionModel =>
      attrsOf(render().find((node) => node.tag === BackupsQuestionDialog) as AnyVnode).model as BackupsQuestionModel;
    return { render, sent, routeSet, question };
  }

  it("asks before a create on this computer with backups under an account with no master password, and creates once it is answered", async () => {
    const { render, sent, routeSet, question } = await stepperOnThisComputer(
      createFormDefaultsWithMasterPassword(false, false),
    );

    trustAndCreate(render);
    await settle();

    expect(question().isAsking).toBe(true);
    expect(question().accountId).toBe("user-1");
    expect(sent).toEqual([]);

    await question().decline();
    await settle();

    expect(sent).toEqual([`POST ${DECLINE_PATH}`, `POST ${CREATE_PATH}`]);
    expect(routeSet).toHaveBeenCalledWith("/creating/op-1");
    expect(question().isAsking).toBe(false);
  });

  it.each([
    ["has a master password", createFormDefaultsWithMasterPassword(true, false)],
    ["answered Not now", createFormDefaultsWithMasterPassword(false, true)],
  ])("asks nothing of an account that %s", async (_name, defaults) => {
    const { render, sent, question } = await stepperOnThisComputer(defaults);

    trustAndCreate(render);
    await settle();

    expect(question().isAsking).toBe(false);
    expect(sent).toEqual([`POST ${CREATE_PATH}`]);
  });

  it("asks when the backend says the account has yet to answer, in place of showing the sentence written for an agent", async () => {
    const { render, sent, routeSet, question } = await stepperOnThisComputer(
      createFormDefaultsWithMasterPassword(true, false),
      (earlierCreateCount) =>
        earlierCreateCount === 0
          ? jsonResponse({ error: "A sentence written for an agent.", code: "master_password_required" }, 409)
          : null,
    );

    trustAndCreate(render);
    await settle();

    expect(question().isAsking).toBe(true);
    expect(allText(render())).not.toContain("A sentence written for an agent.");

    await question().decline();
    await settle();

    expect(sent).toEqual([`POST ${CREATE_PATH}`, `POST ${DECLINE_PATH}`, `POST ${CREATE_PATH}`]);
    expect(routeSet).toHaveBeenCalledWith("/creating/op-1");
  });
});
