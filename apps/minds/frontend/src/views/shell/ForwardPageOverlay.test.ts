// @vitest-environment jsdom
import m from "mithril";
import { afterEach, describe, expect, it } from "vitest";
import type {
  DirectFrameContext,
  ForwardPageActionKind,
  ForwardPageContext,
  ForwardPageNotice,
} from "../../models/forwardPages";
import {
  FORWARD_PAGE_SPINNER_ONLY_MS,
  directFrameNotice,
  forwardPageNotice,
  isNoticeSpinnerOnly,
  parseForwardPageMessage,
} from "../../models/forwardPages";
import { buttonLabelled, mountInBody, primaryButtonLabels } from "../../testing";
import { ForwardPageOverlay } from "./ForwardPageOverlay";

const DESKTOP: ForwardPageContext = {
  isRestartAppAvailable: true,
  isWorkspaceListed: true,
  isSshBlocked: false,
  webWorkspaceUrl: null,
};
const BROWSER: ForwardPageContext = { ...DESKTOP, isRestartAppAvailable: false };
const SSH_BLOCKED_WITH_WEB: ForwardPageContext = {
  ...DESKTOP,
  isSshBlocked: true,
  webWorkspaceUrl: "https://studio.example/web/workspace/agent-ab12",
};

/** Within a page's spinner-only seconds, and after them. */
const EARLY_MS = FORWARD_PAGE_SPINNER_ONLY_MS / 2;
const LATER_MS = 0;

interface MountedOverlay {
  root: HTMLElement;
  /** The actions pressed, in order. */
  actions: ForwardPageActionKind[];
}

/** Mount the overlay for `notice`, `msUntilExplained` before its spinner-only
 * seconds end, as the frame does. */
function mountNotice(notice: ForwardPageNotice, msUntilExplained: number): MountedOverlay {
  const actions: ForwardPageActionKind[] = [];
  const root = mountInBody(() =>
    m(ForwardPageOverlay, {
      notice,
      isSpinnerOnly: isNoticeSpinnerOnly(notice, msUntilExplained),
      workspaceAgentId: "agent-ab12",
      onAction: (kind) => actions.push(kind),
    }),
  );
  return { root, actions };
}

/** Mount the overlay for the message a proxy page posts. */
function mountForMessage(
  data: Record<string, unknown>,
  context: ForwardPageContext,
  msUntilExplained: number,
): MountedOverlay {
  const message = parseForwardPageMessage({ type: "mngr-forward:page", details: "", ...data });
  if (message?.kind !== "report") throw new Error("not a page report");
  return mountNotice(forwardPageNotice(message.report, context), msUntilExplained);
}

/** Mount the overlay for a frame that loads the workspace's own address. */
function mountForDirectFrame(context: DirectFrameContext, msUntilExplained: number): MountedOverlay {
  const notice = directFrameNotice(context);
  if (notice === null) throw new Error("no notice for this workspace");
  return mountNotice(notice, msUntilExplained);
}

afterEach(() => {
  document.body.replaceChildren();
});

describe("ForwardPageOverlay", () => {
  it("shows only the spinner while a wait may still resolve, then why", () => {
    const report = { reason: "NOT_LISTENING", status: 503 };
    const early = mountForMessage(report, DESKTOP, EARLY_MS);
    expect(early.root.querySelector(".spinner")).not.toBeNull();
    expect(early.root.textContent?.trim()).toBe("Loading workspace");

    const later = mountForMessage(report, DESKTOP, LATER_MS);
    expect(later.root.querySelector(".spinner")).not.toBeNull();
    expect(later.root.textContent).toContain("This workspace isn't answering right now.");
  });

  it("shows a connection this device could not build at once, with Restart Imbue Studio, still re-attempting", () => {
    const { root, actions } = mountForMessage({ reason: "LOCAL_CONNECTION_FAILED", status: 503 }, DESKTOP, EARLY_MS);

    expect(root.querySelector(".spinner")).not.toBeNull();
    const notice = root.querySelector("#forward-page-error") as HTMLElement;
    expect(notice.textContent).toContain("Imbue Studio can't connect to this workspace from this device.");
    buttonLabelled(notice, "Restart Imbue Studio").click();
    expect(actions).toEqual(["restart-app"]);
    expect(buttonLabelled(notice, "Report a bug")).toBeDefined();
  });

  it("waits out a refusal by this device's end of the connection with the spinner alone, offering no restart", () => {
    const { root } = mountForMessage({ reason: "LOCAL_TUNNEL_REFUSED", status: 503 }, DESKTOP, LATER_MS);

    expect(root.querySelector(".spinner")).not.toBeNull();
    expect(root.textContent?.trim()).toBe("Loading workspace");
    expect(() => buttonLabelled(root, "Restart Imbue Studio")).toThrow();
  });

  it("offers no restart in a browser, and says where the app to restart runs", () => {
    const { root } = mountForMessage({ reason: "LOCAL_CONNECTION_FAILED", status: 503 }, BROWSER, EARLY_MS);

    expect(root.textContent).toContain("Restarting the Imbue Studio app on the computer running it usually fixes this.");
    expect(() => buttonLabelled(root, "Restart Imbue Studio")).toThrow();
  });

  it("offers Restart Imbue Studio first and Try again beside it for a dropped connection, with the proxy's answer behind See details", () => {
    const { root, actions } = mountForMessage(
      { reason: "CONNECTION_LOST", status: 502, details: "Backend connection lost" },
      DESKTOP,
      EARLY_MS,
    );

    expect(root.querySelector(".spinner")).toBeNull();
    expect(root.textContent).toContain("The connection to this workspace dropped.");
    expect(root.textContent).not.toContain("Backend connection lost");
    buttonLabelled(root, "See details").click();
    m.redraw.sync();
    expect(root.textContent).toContain("HTTP 502 CONNECTION_LOST: Backend connection lost");

    expect(primaryButtonLabels(root)).toEqual(["Restart Imbue Studio"]);
    buttonLabelled(root, "Restart Imbue Studio").click();
    buttonLabelled(root, "Try again").click();
    expect(actions).toEqual(["restart-app", "try-again"]);
  });

  it("waits out the spinner-only seconds for an unlisted workspace discovery does not know, then offers the way back", () => {
    const unlisted: ForwardPageContext = { ...DESKTOP, isWorkspaceListed: false };
    const report = { reason: "UNKNOWN_AGENT", status: 503 };
    // Before the list loads, a real workspace looks unlisted.
    expect(mountForMessage(report, unlisted, EARLY_MS).root.textContent?.trim()).toBe("Loading workspace");

    const { root, actions } = mountForMessage(report, unlisted, LATER_MS);
    expect(root.textContent).toContain("This workspace isn't in your workspaces list. It may have been removed.");
    expect(() => buttonLabelled(root, "Report a bug")).toThrow();
    buttonLabelled(root, "Back to workspaces").click();
    expect(actions).toEqual(["back-to-workspaces"]);
  });

  it("waits out the spinner-only seconds for a listed workspace discovery does not know, then offers the way back", () => {
    const report = { reason: "UNKNOWN_AGENT", status: 503 };
    // A workspace created since its provider last reported is unknown for a moment.
    expect(mountForMessage(report, DESKTOP, EARLY_MS).root.textContent?.trim()).toBe("Loading workspace");

    const { root, actions } = mountForMessage(report, DESKTOP, LATER_MS);
    expect(root.querySelector(".spinner")).not.toBeNull();
    const notice = root.querySelector("#forward-page-error") as HTMLElement;
    expect(notice.textContent).toContain("Imbue Studio can't find this workspace right now.");
    buttonLabelled(notice, "Back to workspaces").click();
    expect(actions).toEqual(["back-to-workspaces"]);
    expect(buttonLabelled(notice, "Report a bug")).toBeDefined();
  });

  it("names a network that blocks SSH at once, still re-attempting, and offers the workspace on the web", () => {
    const { root, actions } = mountForMessage({ reason: "UNREACHABLE", status: 503 }, SSH_BLOCKED_WITH_WEB, EARLY_MS);

    expect(root.querySelector(".spinner")).not.toBeNull();
    expect(root.textContent).toContain("This network is blocking Imbue Studio");
    expect(root.textContent).not.toContain("Loading workspace");
    const notice = root.querySelector("#forward-page-error") as HTMLElement;
    expect(notice.textContent).toContain("This network blocks the connection Imbue Studio uses (SSH)");
    expect(notice.textContent).toContain("This workspace has web access enabled, so open it in Studio on the web instead.");
    expect(notice.textContent).not.toContain("Try a different network");
    buttonLabelled(notice, "Open in Studio on the web").click();
    expect(actions).toEqual(["open-on-web"]);
  });

  it("offers no web link over a blocked network when the web cannot open the workspace either", () => {
    const { root } = mountForMessage(
      { reason: "NOT_ANSWERING", status: 503 },
      { ...SSH_BLOCKED_WITH_WEB, webWorkspaceUrl: null },
      EARLY_MS,
    );

    expect(root.textContent).toContain("This network is blocking Imbue Studio");
    expect(root.textContent).toContain("Try a different network, such as a phone hotspot.");
    expect(() => buttonLabelled(root, "Open in Studio on the web")).toThrow();
  });

  it("names the network for a listed workspace discovery could not read over it", () => {
    const { root } = mountForMessage({ reason: "UNKNOWN_AGENT", status: 503 }, SSH_BLOCKED_WITH_WEB, EARLY_MS);

    expect(root.textContent).toContain("This network is blocking Imbue Studio");
    expect(root.textContent).not.toContain("Imbue Studio can't find this workspace right now.");
    expect(buttonLabelled(root, "Open in Studio on the web")).toBeDefined();
  });

  it("leaves a wait for a provider still to report, and a workspace the list does not hold, to their own copy on a blocked network", () => {
    const pending = mountForMessage({ reason: "DISCOVERY_PENDING", status: 503 }, SSH_BLOCKED_WITH_WEB, LATER_MS);
    expect(pending.root.textContent).toContain("Imbue Studio is still looking for this workspace.");
    expect(pending.root.textContent).not.toContain("This network is blocking Imbue Studio");

    const unlisted = mountForMessage(
      { reason: "UNKNOWN_AGENT", status: 503 },
      { ...SSH_BLOCKED_WITH_WEB, isWorkspaceListed: false },
      LATER_MS,
    );
    expect(unlisted.root.textContent).toContain("This workspace isn't in your workspaces list.");
  });

  it("keeps a connection this device could not build on its own restart notice on a blocked network", () => {
    const { root, actions } = mountForMessage(
      { reason: "LOCAL_CONNECTION_FAILED", status: 503 },
      SSH_BLOCKED_WITH_WEB,
      EARLY_MS,
    );

    expect(root.textContent).not.toContain("This network is blocking Imbue Studio");
    buttonLabelled(root, "Restart Imbue Studio").click();
    expect(actions).toEqual(["restart-app"]);
  });

  it("waits out the spinner-only seconds while a provider has yet to report, then says it is still looking and offers the way back", () => {
    const report = { reason: "DISCOVERY_PENDING", status: 503 };
    expect(mountForMessage(report, DESKTOP, EARLY_MS).root.textContent?.trim()).toBe("Loading workspace");

    const { root, actions } = mountForMessage(report, DESKTOP, LATER_MS);
    expect(root.querySelector(".spinner")).not.toBeNull();
    expect(root.textContent).toContain("Imbue Studio is still looking for this workspace.");
    expect(root.textContent).not.toContain("can't find");
    expect(root.querySelector("#forward-page-error")).toBeNull();
    buttonLabelled(root, "Back to workspaces").click();
    expect(actions).toEqual(["back-to-workspaces"]);
  });
});

describe("ForwardPageOverlay over a frame that loads the workspace's own address", () => {
  it("says nothing over a workspace that may answer", () => {
    for (const liveness of ["RUNNING", "UNKNOWN", ""]) {
      expect(directFrameNotice({ isListLoaded: true, liveness, isStartOffered: true })).toBeNull();
    }
  });

  it("says a stopped workspace is stopped at once, and offers to start it", () => {
    const { root, actions } = mountForDirectFrame(
      { isListLoaded: true, liveness: "STOPPED", isStartOffered: true },
      EARLY_MS,
    );

    expect(root.querySelector(".spinner")).toBeNull();
    expect(root.textContent).toContain("This workspace is stopped");
    expect(primaryButtonLabels(root)).toEqual(["Start workspace"]);
    buttonLabelled(root, "Start workspace").click();
    buttonLabelled(root, "Back to workspaces").click();
    expect(actions).toEqual(["start-workspace", "back-to-workspaces"]);
    expect(() => buttonLabelled(root, "Report a bug")).toThrow();
  });

  it("offers no start for a stop that is not the owner's to end, or one still under way", () => {
    const held = mountForDirectFrame({ isListLoaded: true, liveness: "STOPPED", isStartOffered: false }, EARLY_MS);
    expect(held.root.textContent).toContain("This workspace is stopped");
    expect(() => buttonLabelled(held.root, "Start workspace")).toThrow();
    expect(buttonLabelled(held.root, "Back to workspaces")).toBeDefined();

    const stopping = mountForDirectFrame({ isListLoaded: true, liveness: "STOPPING", isStartOffered: true }, EARLY_MS);
    expect(stopping.root.textContent).toContain("This workspace is stopping");
    expect(() => buttonLabelled(stopping.root, "Start workspace")).toThrow();
  });

  it("shows a workspace that is starting as a wait, with nothing to press", () => {
    const { root } = mountForDirectFrame({ isListLoaded: true, liveness: "STARTING", isStartOffered: true }, LATER_MS);

    expect(root.querySelector(".spinner")).not.toBeNull();
    expect(root.textContent?.trim()).toBe("Starting workspace");
    expect(root.querySelectorAll("button")).toHaveLength(0);
  });

  it("waits for the list, then waits out the spinner-only seconds before calling a workspace unlisted", () => {
    const unread = mountForDirectFrame({ isListLoaded: false, liveness: null, isStartOffered: false }, LATER_MS);
    expect(unread.root.querySelector(".spinner")).not.toBeNull();
    expect(unread.root.textContent?.trim()).toBe("Loading workspace");

    const unlisted: DirectFrameContext = { isListLoaded: true, liveness: null, isStartOffered: false };
    expect(mountForDirectFrame(unlisted, EARLY_MS).root.textContent?.trim()).toBe("Loading workspace");

    const { root, actions } = mountForDirectFrame(unlisted, LATER_MS);
    expect(root.textContent).toContain("This workspace isn't in your workspaces list. It may have been removed.");
    expect(() => buttonLabelled(root, "Report a bug")).toThrow();
    buttonLabelled(root, "Back to workspaces").click();
    expect(actions).toEqual(["back-to-workspaces"]);
  });
});
