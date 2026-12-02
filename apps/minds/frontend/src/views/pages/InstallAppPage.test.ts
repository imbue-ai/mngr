import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests, getAppContext, registerAppContext } from "../../app-context";
import { createEmptyStores } from "../../models/boot";
import type { UiWorkspaceEntry } from "../../platform/feed/messages";
import { ShellState } from "../shell/shell-state";
import type { AnyVnode } from "../../testing";
import {
  allText,
  attrsOf,
  byId,
  collectVnodes,
  createFormDefaults,
  jsonResponse,
  required,
  settle,
  sharedWorkspaceEntry,
  workspacesMessage,
} from "../../testing";
import { ButtonSubmit } from "../components/Button";
import { ErrorNotice } from "../components/ErrorDisplay";
import { InstallAppPage } from "./InstallAppPage";
import { PresetCards } from "./create/PresetCards";
import type { PresetName } from "./create/form-model";

afterEach(() => {
  clearAppContextForTests();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const APP_URL = "https://github.com/example/todo-app-81230";
const TEMPLATE_URL = "https://github.com/imbue-ai/default-workspace-template.git";
const TEMPLATE_REF = "minds-v9.9.9";

/** What the page was asked: every request it made, in order. */
type Requests = [string, RequestInit | undefined][];

interface MountedPage {
  render: () => AnyVnode[];
  requests: Requests;
  routeSet: ReturnType<typeof vi.fn>;
  routedToHub: unknown[][];
  entered: string[];
  /** Answer the pending add-to-workspace request. */
  answerInstall: (response: Response) => void;
}

/** The install page on `route`, in the device's window, with `entries` as the workspaces it lists. */
async function mountInstallPage(
  route: Record<string, string>,
  entries: UiWorkspaceEntry[] = workspacesMessage().workspaces,
): Promise<MountedPage> {
  const stores = createEmptyStores();
  const shell = new ShellState(stores);
  shell.accountId = "local";
  registerAppContext({ stores, shell });
  stores.workspaces.applyWorkspacesMessage({ ...workspacesMessage(), workspaces: entries });
  const entered: string[] = [];
  vi.spyOn(shell, "enterWorkspace").mockImplementation((anyId: string) => {
    entered.push(anyId);
  });
  const routedToHub: unknown[][] = [];
  vi.spyOn(shell, "routeToHub").mockImplementation((...args: unknown[]) => {
    routedToHub.push(args);
  });
  vi.spyOn(m, "redraw").mockImplementation(() => undefined);
  vi.spyOn(m.route, "param").mockImplementation(((key?: string) =>
    key === undefined ? undefined : route[key]) as typeof m.route.param);
  const routeSet = vi.fn();
  vi.spyOn(m.route, "set").mockImplementation(routeSet);
  vi.stubGlobal("document", { getElementById: () => null });
  const requests: Requests = [];
  let answerInstall: (response: Response) => void = () => undefined;
  vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
    requests.push([url, init]);
    if (url === "/ui/api/apps/install")
      return new Promise<Response>((resolve) => {
        answerInstall = resolve;
      });
    if (url === "/api/v1/workspaces") return Promise.resolve(jsonResponse({ operation_id: "op-app-1" }, 202));
    return Promise.resolve(jsonResponse(createFormDefaults({ account: null })));
  });
  const vnode = m(InstallAppPage) as m.Vnode;
  const page = InstallAppPage(vnode);
  page.oninit?.call(page, vnode);
  await settle();
  return {
    render: () => collectVnodes(page.view.call(page, vnode)),
    requests,
    routeSet,
    routedToHub,
    entered,
    answerInstall: (response) => answerInstall(response),
  };
}

function trust(nodes: AnyVnode[]): void {
  const checkbox = required(nodes.find((node) => attrsOf(node).type === "checkbox"));
  (attrsOf(checkbox).onchange as (event: unknown) => void)({ target: { checked: true } });
}

function pick(nodes: AnyVnode[], name: PresetName): void {
  const cards = required(nodes.find((node) => node.tag === PresetCards));
  (attrsOf(cards).onSelect as (preset: PresetName) => void)(name);
}

function submit(nodes: AnyVnode[]): void {
  const form = required(nodes.find((node) => node.tag === "form"));
  (attrsOf(form).onsubmit as (event: unknown) => void)({ preventDefault: () => undefined });
}

function bodyOf(requests: Requests, url: string): Record<string, unknown> {
  const request = required(requests.find(([requested]) => requested === url));
  return JSON.parse(String(request[1]?.body)) as Record<string, unknown>;
}

/** The workspaces the add branch offers, by the id each row carries. */
function targetRows(nodes: AnyVnode[]): AnyVnode[] {
  return nodes.filter((node) => attrsOf(node)["data-app-target"] !== undefined);
}

describe("InstallAppPage", () => {
  it("opens on the app the link names, with both ways forward", async () => {
    const { render } = await mountInstallPage({ git_url: APP_URL, branch: "v1.4.0" });

    const text = allText(render());

    expect(text).toContain("You've opened an App");
    expect(text).toContain(APP_URL);
    expect(text).toContain("Create a new workspace with this app");
    expect(text).toContain("Add to a workspace");
  });

  it("creates the workspace from the default template at its pinned version, with the app as its own two fields", async () => {
    const { render, requests, routeSet } = await mountInstallPage({
      git_url: APP_URL,
      branch: "v1.4.0",
      start: "create",
    });
    pick(render(), "local");
    expect(allText(render())).toContain("I trust this App");
    // Nothing is created until the app is trusted.
    expect(attrsOf(required(render().find((node) => node.tag === ButtonSubmit))).disabled).toBe(true);
    submit(render());
    await settle();
    expect(requests.map(([url]) => url)).not.toContain("/api/v1/workspaces");

    trust(render());
    submit(render());
    await settle();

    const body = bodyOf(requests, "/api/v1/workspaces");
    expect(body.git_url).toBe(TEMPLATE_URL);
    expect(body.branch).toBe(TEMPLATE_REF);
    expect(body.app_git_url).toBe(APP_URL);
    expect(body.app_branch).toBe("v1.4.0");
    expect(body.launch_mode).toBe("DOCKER");
    expect(routeSet).toHaveBeenCalledWith("/creating/op-app-1");
  });

  it("leaves the app's version to the installer when the link names none", async () => {
    const { render, requests } = await mountInstallPage({ git_url: APP_URL, start: "create" });
    pick(render(), "local");
    trust(render());
    submit(render());
    await settle();

    const body = bodyOf(requests, "/api/v1/workspaces");
    expect(body.app_git_url).toBe(APP_URL);
    expect(body).not.toHaveProperty("app_branch");
  });

  it("offers only the account's own running workspaces to add the app to", async () => {
    const running = workspacesMessage().workspaces[0];
    const stopped = { ...running, id: "agent-cc33", name: "gamma", host_id: "host-dd44", liveness: "STOPPED" };
    const remote = { ...running, id: "agent-ee55", name: "delta", host_id: "host-ff66", is_remote: true };
    const beingCreated = {
      ...running,
      id: "create-attempt-0077",
      name: "epsilon",
      host_id: "",
      create_attempt_state: "IN_FLIGHT",
    };
    const keyNotUsable = { ...running, id: "agent-0099", name: "zeta", host_id: "host-00aa", key_state: "MISSING" };
    const { render } = await mountInstallPage({ git_url: APP_URL, start: "add" }, [
      running,
      stopped,
      remote,
      beingCreated,
      keyNotUsable,
      sharedWorkspaceEntry(),
    ]);

    const rows = targetRows(render());

    expect(rows.map((row) => attrsOf(row)["data-app-target"])).toEqual(["agent-aa11"]);
    expect(allText(render())).toContain("Select a workspace");
  });

  it("says so when no workspace is running, and offers a new one with the app instead", async () => {
    const stopped = { ...workspacesMessage().workspaces[0], liveness: "STOPPED" };
    const { render } = await mountInstallPage({ git_url: APP_URL, start: "add" }, [stopped]);

    expect(targetRows(render())).toEqual([]);
    expect(allText(render())).toContain("You don't have a running workspace.");
    const link = required(render().find((node) => allText(node) === "create a new one with this app"));
    (attrsOf(link).onclick as (event: unknown) => void)({ preventDefault: () => undefined });

    // The create branch: where the workspace runs is picked next, and no workspace list is shown.
    expect(render().some((node) => node.tag === PresetCards)).toBe(true);
    expect(allText(render())).not.toContain("You don't have a running workspace.");
  });

  it("installs nothing until the app is trusted", async () => {
    const { render, requests } = await mountInstallPage({ git_url: APP_URL, start: "add" });

    const [row] = targetRows(render());

    expect(attrsOf(row).onclick).toBeUndefined();
    expect(requests.map(([url]) => url)).not.toContain("/ui/api/apps/install");
  });

  it("installs the app in the workspace picked, says how it went, and opens the workspace on request", async () => {
    const { render, requests, entered, answerInstall } = await mountInstallPage({
      git_url: APP_URL,
      branch: "v1.4.0",
      start: "add",
    });
    trust(render());
    (attrsOf(targetRows(render())[0]).onclick as () => void)();

    expect(bodyOf(requests, "/ui/api/apps/install")).toEqual({
      workspace_agent_id: "agent-aa11",
      git_url: APP_URL,
      branch: "v1.4.0",
    });
    expect(allText(required(byId(render(), "app-add-installing")))).toContain("Installing in alpha");

    answerInstall(
      jsonResponse({
        result: "INSTALLED",
        message: "todo is installed. A chat in the workspace is setting it up with you.",
      }),
    );
    await settle();

    expect(allText(required(byId(render(), "app-add-result")))).toBe(
      "todo is installed. A chat in the workspace is setting it up with you.",
    );
    const open = required(render().find((node) => allText(node) === "Open alpha" && attrsOf(node).onclick));
    (attrsOf(open).onclick as () => void)();
    expect(entered).toEqual(["agent-aa11"]);
  });

  it("says a workspace must be updated first when its template has no installer, and lets another be picked", async () => {
    const { render, answerInstall } = await mountInstallPage({ git_url: APP_URL, start: "add" });
    trust(render());
    (attrsOf(targetRows(render())[0]).onclick as () => void)();

    answerInstall(
      jsonResponse(
        { error: "This workspace must be updated before it can install apps.", code: "INSTALLER_MISSING" },
        409,
      ),
    );
    await settle();

    const notice = required(render().find((node) => node.tag === ErrorNotice));
    const error = attrsOf(notice).error as { message: string };
    expect(error.message).toBe("This workspace must be updated before it can install apps.");
    const [action] = attrsOf(notice).actions as { label: string; onclick: () => void }[];
    action.onclick();
    expect(targetRows(render())).toHaveLength(1);
  });

  it("keeps the installer's own words behind the refusal of an install that fell short", async () => {
    const { render, answerInstall } = await mountInstallPage({ git_url: APP_URL, start: "add" });
    trust(render());
    (attrsOf(targetRows(render())[0]).onclick as () => void)();

    answerInstall(
      jsonResponse(
        {
          error: "The app wasn't installed: something in the workspace already uses a name it needs.",
          detail: "skill todo-triage",
          code: "COLLISION",
        },
        502,
      ),
    );
    await settle();

    const error = attrsOf(required(render().find((node) => node.tag === ErrorNotice))).error as {
      message: string;
      details: string;
    };
    expect(error.message).toBe("The app wasn't installed: something in the workspace already uses a name it needs.");
    expect(error.details).toContain("skill todo-triage");
  });

  it("is the full page even when the link arrives over a workspace", async () => {
    const { render } = await mountInstallPage({ git_url: APP_URL, workspace: "agent-aa11" });

    // The Template stepper's modal names the workspace it floats over; an App link always picks one itself.
    expect(allText(render())).toContain("Add to a workspace");
    expect(allText(render())).not.toContain("Add to alpha");
  });

  it("lands on the account's home page when the link names no app", async () => {
    const { render, routedToHub } = await mountInstallPage({});

    expect(render()).toEqual([]);
    expect(routedToHub).toEqual([[]]);
    expect(getAppContext().shell.accountId).toBe("local");
  });
});
