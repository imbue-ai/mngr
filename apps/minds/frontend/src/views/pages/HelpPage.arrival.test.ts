// @vitest-environment jsdom
//
// Mounted under the real router rather than rendered by hand: what is under
// test is the page's behavior when Mithril keeps its instance across a /help
// param change, which only the real m.route does.
import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests, registerAppContext } from "../../app-context";
import { createEmptyStores } from "../../models/boot";
import {
  forgetHelpDrafts,
  setPendingHelpLaunch,
  stagedHelpLaunchWorkspace,
  takePendingHelpLaunch,
} from "../../models/help";
import type { PlatformAdapter } from "../../platform/adapter";
import {
  jsonResponse,
  platformOverFetch,
  settle,
  withoutComputer,
  workspacesMessage,
} from "../../testing";
import { ShellState } from "../shell/shell-state";
import { HelpPage } from "./HelpPage";

// The adapter the page finds as the running app's, for a case on a platform
// of its own; the desktop's otherwise.
const running = vi.hoisted(() => ({
  platform: null as PlatformAdapter | null,
}));
vi.mock("../../platform/current", async (importOriginal) => {
  const original =
    await importOriginal<typeof import("../../platform/current")>();
  return { getPlatform: () => running.platform ?? original.getPlatform() };
});

const ALPHA = "agent-aa11";
const BETA = "agent-cc33";

const ROUTES: m.RouteDefs = {
  "/help": HelpPage,
  "/workspace/:workspaceId": { view: () => m("div#machine-surface") },
};

let root: HTMLElement | null = null;

afterEach(async () => {
  takePendingHelpLaunch();
  // Let any route.set still in flight resolve before the router is torn down,
  // so it cannot remount into the next test's root.
  await settle();
  if (root !== null) {
    m.mount(root, null);
    root.remove();
    root = null;
  }
  // After the unmount, which keeps what the page's form held.
  forgetHelpDrafts();
  localStorage.clear();
  clearAppContextForTests();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  running.platform = null;
});

/** A shell that knows machines alpha and beta, so an agent's ask is staged
 * with its machine's name the way the app stages it. */
function shellWithTwoMachines(): ShellState {
  const shell = new ShellState(createEmptyStores());
  const [alpha] = workspacesMessage().workspaces;
  shell.stores.workspaces.applyWorkspacesMessage(
    workspacesMessage({
      workspaces: [
        alpha,
        { ...alpha, id: BETA, name: "beta", host_id: "host-dd44" },
      ],
      restorable_workspace_ids: [ALPHA, BETA],
    }),
  );
  registerAppContext({ stores: shell.stores, shell });
  return shell;
}

/** Mount the router on a machine's own surface, the way a window sits before
 * an agent in it asks for a report. */
function openOnMachine(agentId: string): void {
  window.history.replaceState(null, "", `#!/workspace/${agentId}`);
  root = document.createElement("div");
  document.body.appendChild(root);
  m.route(root, "/help", ROUTES);
}

/** Open Help with alpha's agent report on it, as its first arrival does. */
function openAlphaReport(description = "alpha's diagnosis"): void {
  setPendingHelpLaunch({
    workspaceAgentId: ALPHA,
    description,
    isAgentReport: true,
    workspaceName: "alpha",
  });
  window.history.replaceState(null, "", `#!/help?workspace=${ALPHA}`);
  root = document.createElement("div");
  document.body.appendChild(root);
  m.route(root, "/help", ROUTES);
}

/** Let a route.set land, then draw what it landed on. */
async function landRoute(): Promise<void> {
  await settle();
  m.redraw.sync();
}

/** Wait for a dismissal to take the route off /help, then draw where it
 * landed. Polled rather than settled: jsdom traverses history.back() a few
 * ticks after a route.set would have landed. */
async function landDismissal(): Promise<void> {
  await vi.waitFor(() => expect(m.route.get()).not.toMatch(/^\/help/));
  await landRoute();
}

/** An agent's report arriving while Help is up: staged, the redraw index.ts
 * asks for while the route still names the previous machine, then the route
 * landing on the reporting machine. */
async function arriveReport(
  shell: ShellState,
  workspaceAgentId: string,
  description: string,
): Promise<void> {
  shell.openHelpForAgentAsk(workspaceAgentId, description);
  m.redraw.sync();
  await landRoute();
}

function formDescription(): string | null {
  const textarea = document.getElementById("help-description");
  return textarea === null ? null : (textarea as HTMLTextAreaElement).value;
}

function pageText(): string {
  return root?.textContent ?? "";
}

function clickButton(label: string): void {
  const button = Array.from(document.querySelectorAll("button")).find(
    (candidate) => candidate.textContent === label,
  );
  if (button === undefined) throw new Error(`no ${label} button on screen`);
  button.click();
}

function stubReportPost(
  respond: () => Promise<Response>,
): ReturnType<typeof vi.fn> {
  const fetchMock = vi.fn((_url: string, _init?: RequestInit) => respond());
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function postedReport(
  fetchMock: ReturnType<typeof vi.fn>,
  index: number,
): Record<string, unknown> {
  const [url, init] = fetchMock.mock.calls[index] as [string, RequestInit];
  expect(url).toBe("/help/report");
  return JSON.parse(String(init.body)) as Record<string, unknown>;
}

async function sendAlphaReportThrough(): Promise<void> {
  stubReportPost(async () => jsonResponse({ event_id: "evt-alpha" }));
  clickButton("Send report");
  await settle();
  m.redraw.sync();
  expect(pageText()).toContain("Thanks!");
  expect(pageText()).toContain("evt-alpha");
}

describe("HelpPage when another report arrives while it is up", () => {
  it("rebuilds the form for a report from another machine once the route names it", async () => {
    const shell = shellWithTwoMachines();
    openAlphaReport();
    expect(formDescription()).toBe("alpha's diagnosis");

    shell.openHelpForAgentAsk(BETA, "beta's diagnosis");
    // The redraw index.ts asks for right after the ask, while the route still
    // names alpha: beta's report must neither show under alpha nor be spent.
    m.redraw.sync();
    expect(formDescription()).toBe("alpha's diagnosis");
    expect(stagedHelpLaunchWorkspace()).toBe(BETA);

    await landRoute();

    expect(formDescription()).toBe("beta's diagnosis");
    expect(pageText()).toContain("An agent in workspace beta wants to submit");
    expect(takePendingHelpLaunch()).toBeNull();
    const fetchMock = stubReportPost(async () =>
      jsonResponse({ event_id: "evt-beta" }),
    );
    clickButton("Send report");
    await settle();
    expect(postedReport(fetchMock, 0)).toMatchObject({
      workspace_agent_id: BETA,
      description: "beta's diagnosis",
    });
  });

  it("shows a second report from the same machine", async () => {
    const shell = shellWithTwoMachines();
    openAlphaReport("first diagnosis");

    await arriveReport(shell, ALPHA, "second diagnosis");

    expect(formDescription()).toBe("second diagnosis");
    expect(takePendingHelpLaunch()).toBeNull();
  });

  it("keeps the form of a report being sent, which ends on its own Thanks", async () => {
    const shell = shellWithTwoMachines();
    openAlphaReport();
    let answerPost: (response: Response) => void = () => undefined;
    const fetchMock = stubReportPost(
      () =>
        new Promise<Response>((resolve) => {
          answerPost = resolve;
        }),
    );
    clickButton("Send report");
    m.redraw.sync();

    await arriveReport(shell, BETA, "beta's diagnosis");

    expect(formDescription()).toBe("alpha's diagnosis");
    expect(pageText()).toContain("Sending...");
    expect(postedReport(fetchMock, 0)).toMatchObject({
      workspace_agent_id: ALPHA,
      description: "alpha's diagnosis",
    });
    answerPost(jsonResponse({ event_id: "evt-alpha" }));
    await landRoute();
    expect(pageText()).toContain("evt-alpha");
    expect(formDescription()).toBeNull();
  });

  it("keeps a form the user has written in, and shows the arrival after its Thanks", async () => {
    const shell = shellWithTwoMachines();
    openAlphaReport();
    const textarea = document.getElementById(
      "help-description",
    ) as HTMLTextAreaElement;
    textarea.value = "my own words";
    textarea.dispatchEvent(new Event("input"));

    await arriveReport(shell, BETA, "beta's diagnosis");

    expect(formDescription()).toBe("my own words");
    await sendAlphaReportThrough();
    clickButton("Done");
    await landRoute();
    expect(formDescription()).toBe("beta's diagnosis");
    expect(takePendingHelpLaunch()).toBeNull();
  });

  it("keeps a report whose send failed, and shows the arrival after a retry's Thanks", async () => {
    const shell = shellWithTwoMachines();
    openAlphaReport();
    stubReportPost(async () => jsonResponse({ error: "upstream down" }, 502));
    clickButton("Send report");
    await settle();
    m.redraw.sync();
    expect(pageText()).toContain("upstream down");

    await arriveReport(shell, BETA, "beta's diagnosis");

    expect(formDescription()).toBe("alpha's diagnosis");
    await sendAlphaReportThrough();
    clickButton("Done");
    await landRoute();
    expect(formDescription()).toBe("beta's diagnosis");
    expect(takePendingHelpLaunch()).toBeNull();
  });

  it("holds a report that arrives on the Thanks screen until Done, then shows it", async () => {
    const shell = shellWithTwoMachines();
    openAlphaReport();
    await sendAlphaReportThrough();

    await arriveReport(shell, BETA, "beta's diagnosis");
    expect(pageText()).toContain("evt-alpha");
    expect(formDescription()).toBeNull();

    clickButton("Done");
    await landRoute();

    expect(formDescription()).toBe("beta's diagnosis");
    expect(pageText()).toContain("An agent in workspace beta wants to submit");
    expect(m.route.param("workspace")).toBe(BETA);
    expect(takePendingHelpLaunch()).toBeNull();
  });

  it("reopens for a report held on the Thanks screen when Help is navigated away from", async () => {
    // Every other way off the Thanks screen -- the close X, the backdrop,
    // Escape, a titlebar switch, the sidebar, Back -- is a navigation away
    // from /help, which is what this stands in for.
    const shell = shellWithTwoMachines();
    openAlphaReport();
    await sendAlphaReportThrough();
    await arriveReport(shell, BETA, "beta's diagnosis");

    m.route.set(`/workspace/${ALPHA}`);
    await landRoute();
    await landRoute();

    expect(m.route.get()).toBe(`/help?workspace=${BETA}`);
    expect(formDescription()).toBe("beta's diagnosis");
    expect(takePendingHelpLaunch()).toBeNull();
  });
});

describe("HelpPage closing", () => {
  it("closes on the X when a second ask arrived before the first had landed", async () => {
    // Both asks are made before either /help lands (m.route.get() trails
    // route.set), so a history-walking close would land on the other /help.
    const shell = shellWithTwoMachines();
    openOnMachine(ALPHA);
    await landRoute();

    shell.openHelpForAgentAsk(ALPHA, "first diagnosis");
    shell.openHelpForAgentAsk(ALPHA, "second diagnosis");
    await landRoute();
    expect(formDescription()).toBe("second diagnosis");

    expect(shell.dismissAppOverlay()).toBe(true);
    await landDismissal();

    expect(m.route.get()).toBe(`/workspace/${ALPHA}`);
    expect(document.getElementById("machine-surface")).not.toBeNull();
    expect(formDescription()).toBeNull();
  });

  it("returns to the reporting machine on Done, not to whatever was on screen before", async () => {
    // Whatever sits under the report in history (here another machine's
    // surface) is not where Done goes.
    const shell = shellWithTwoMachines();
    openOnMachine(BETA);
    await landRoute();
    shell.openHelpForAgentAsk(ALPHA, "alpha's diagnosis");
    await landRoute();

    await sendAlphaReportThrough();
    clickButton("Done");
    await landDismissal();

    expect(m.route.get()).toBe(`/workspace/${ALPHA}`);
    expect(formDescription()).toBeNull();
    expect(pageText()).not.toContain("Thanks!");
  });
});

describe("a link that carries a report of its own", () => {
  const LINK =
    "#!/help?agent_report=1&workspace_name=Prod&description=written%20by%20the%20link";

  async function followLink(): Promise<void> {
    shellWithTwoMachines();
    window.history.replaceState(null, "", LINK);
    root = document.createElement("div");
    document.body.appendChild(root);
    m.route(root, "/help", ROUTES);
    await landRoute();
  }

  it("fills the form where the user's computer hands the page an agent's report", async () => {
    await followLink();

    expect(formDescription()).toBe("written by the link");
    expect(pageText()).toContain(
      "An agent in workspace Prod wants to submit this report:",
    );
  });

  it("fills nothing where no computer is behind the page, since whoever wrote the link wrote the report", async () => {
    running.platform = withoutComputer(
      platformOverFetch(() => Promise.reject(new Error("nothing is asked"))),
      { hasBugReports: true },
    );

    await followLink();

    expect(formDescription()).toBe("");
    expect(pageText()).not.toContain("wants to submit this report");
    expect(pageText()).not.toContain("Prod");
  });
});

describe("HelpPage closed and opened again", () => {
  it("keeps an agent’s report until discard is confirmed and leaves it gone on reopen", async () => {
    shellWithTwoMachines();
    openAlphaReport();
    expect(pageText()).not.toContain("Start over");

    async function reopen(): Promise<void> {
      m.route.set(`/workspace/${ALPHA}`);
      await landRoute();
      m.route.set("/help", { workspace: ALPHA });
      await landRoute();
    }

    await reopen();
    expect(pageText()).toContain("We reopened the agent’s unsent report.");
    clickButton("Start over");
    m.redraw.sync();
    expect(pageText()).toContain("Discard this report?");
    expect(pageText()).not.toContain("Start over");
    expect(document.activeElement?.textContent).toBe("Cancel");
    expect(formDescription()).toBe("alpha's diagnosis");
    clickButton("Cancel");
    m.redraw.sync();
    expect(pageText()).not.toContain("Discard this report?");
    expect(pageText()).toContain("We reopened the agent’s unsent report.");
    expect(document.activeElement?.textContent).toBe("Start over");
    expect(formDescription()).toBe("alpha's diagnosis");

    clickButton("Start over");
    m.redraw.sync();
    clickButton("Discard");
    m.redraw.sync();
    expect(formDescription()).toBe("");
    expect(pageText()).not.toContain("An agent in workspace");
    expect(pageText()).not.toContain("Start over");
    await reopen();
    expect(formDescription()).toBe("");
  });

  it.each([
    ["", "We reopened your unsent report."],
    [
      "Connection failed",
      "We reopened your unsent report with its error details.",
    ],
  ])(
    "explains restored content and protects it during send (error: %s)",
    async (errorDetails, message) => {
      shellWithTwoMachines();
      openOnMachine(ALPHA);
      await landRoute();
      setPendingHelpLaunch({ workspaceAgentId: ALPHA, errorDetails });
      m.route.set("/help", { workspace: ALPHA });
      await landRoute();
      if (!errorDetails) {
        const textarea = document.getElementById(
          "help-description",
        ) as HTMLTextAreaElement;
        textarea.value = "The sidebar froze";
        textarea.dispatchEvent(new Event("input"));
      }
      m.route.set(`/workspace/${ALPHA}`);
      await landRoute();
      m.route.set("/help", { workspace: ALPHA });
      await landRoute();

      expect(pageText()).toContain(message);
      clickButton("Start over");
      m.redraw.sync();
      stubReportPost(async () => jsonResponse({ event_id: "evt-alpha" }));
      clickButton("Send report");
      m.redraw.sync();
      expect(
        document.querySelector("#help-discard-draft:disabled"),
      ).not.toBeNull();
      await settle();
      m.redraw.sync();
      expect(pageText()).toContain("Thanks!");
    },
  );

  it("brings back an agent's report, with the user's edits, when Help reopens over its machine", async () => {
    shellWithTwoMachines();
    openAlphaReport();
    const textarea = document.getElementById(
      "help-description",
    ) as HTMLTextAreaElement;
    textarea.value = "alpha's diagnosis\n\nalso the sidebar froze";
    textarea.dispatchEvent(new Event("input"));

    m.route.set(`/workspace/${ALPHA}`);
    await landRoute();
    expect(formDescription()).toBeNull();
    m.route.set("/help", { workspace: ALPHA });
    await landRoute();

    expect(formDescription()).toBe(
      "alpha's diagnosis\n\nalso the sidebar froze",
    );
    expect(pageText()).toContain("An agent in workspace alpha wants to submit");
  });

  it("opens an empty form once the report was sent", async () => {
    shellWithTwoMachines();
    openAlphaReport();
    await sendAlphaReportThrough();

    m.route.set(`/workspace/${ALPHA}`);
    await landRoute();
    m.route.set("/help", { workspace: ALPHA });
    await landRoute();

    expect(formDescription()).toBe("");
  });

  it("brings back an agent's report after the app reloads", async () => {
    shellWithTwoMachines();
    openAlphaReport();
    m.route.set(`/workspace/${ALPHA}`);
    await landRoute();
    forgetHelpDrafts();

    m.route.set("/help", { workspace: ALPHA });
    await landRoute();

    expect(formDescription()).toBe("alpha's diagnosis");
    expect(pageText()).toContain("An agent in workspace alpha wants to submit");
  });
});
