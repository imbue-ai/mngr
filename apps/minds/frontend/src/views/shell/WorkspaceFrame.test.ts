import { afterEach, describe, expect, it, vi } from "vitest";
import type {
  WorkspaceLinkHandlingReport,
  WorkspaceLinkPromises,
} from "../../electron-bridge";
import type { ProviderRelayAnswer } from "../../models/providerRelay";
import type { WorkspaceReporting } from "../../models/welcomeChatArrival";
import type { PermissionResolutionEntry } from "./WorkspaceFrame";
import {
  FrameLinkHandling,
  FrameWorkspaceColor,
  buildEmbedHandlers,
  fetchPermissionResolutionEntries,
  openRequestOnceHeld,
  pushResolutionSnapshot,
  requestIdFromMessage,
  workspaceFrameAllow,
} from "./WorkspaceFrame";

describe("workspaceFrameAllow", () => {
  const directivesOf = (allow: string): string[] =>
    allow.split(";").map((part) => part.trim());

  it("delegates the clipboard, fullscreen, and an audio input to a workspace given the microphone", () => {
    expect(directivesOf(workspaceFrameAllow(true)).sort()).toEqual([
      "clipboard-read *",
      "clipboard-write *",
      "fullscreen *",
      "microphone *",
    ]);
  });

  it("delegates no audio input to a workspace the microphone is held back from", () => {
    expect(directivesOf(workspaceFrameAllow(false)).sort()).toEqual([
      "clipboard-read *",
      "clipboard-write *",
      "fullscreen *",
    ]);
  });
});

// The pattern as the embed contract module has it:
// apps/minds/imbue/minds/desktop_client/static/embed_contract.js.
const REQUEST_ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/;

describe("requestIdFromMessage", () => {
  it("keeps the request the workspace named", () => {
    expect(
      requestIdFromMessage({ requestId: "evt-9f2c41" }, REQUEST_ID_PATTERN),
    ).toBe("evt-9f2c41");
  });

  it("names no request when the id is missing or off-shape", () => {
    expect(requestIdFromMessage({}, REQUEST_ID_PATTERN)).toBeNull();
    expect(
      requestIdFromMessage({ requestId: 42 }, REQUEST_ID_PATTERN),
    ).toBeNull();
    expect(
      requestIdFromMessage({ requestId: "" }, REQUEST_ID_PATTERN),
    ).toBeNull();
    // Path / query / whitespace characters must never reach the selection.
    expect(
      requestIdFromMessage({ requestId: "evt-1/../admin" }, REQUEST_ID_PATTERN),
    ).toBeNull();
    expect(
      requestIdFromMessage({ requestId: "evt-1?x=1" }, REQUEST_ID_PATTERN),
    ).toBeNull();
    expect(
      requestIdFromMessage({ requestId: "evt-1 evt-2" }, REQUEST_ID_PATTERN),
    ).toBeNull();
    expect(
      requestIdFromMessage({ requestId: "a".repeat(129) }, REQUEST_ID_PATTERN),
    ).toBeNull();
  });
});

// A stand-in for the contract module: only the message-type constants and
// the id pattern matter to the handler map.
function makeContract() {
  return {
    OPEN_REQUEST_MODAL: "minds:open-request-modal",
    OPEN_HELP: "minds:open-help",
    OPEN_AI_KEYS_PAGE: "minds:open-ai-keys-page",
    OPEN_AI_KEYS_ACK: "minds:open-ai-keys-ack",
    PROVIDER_SIGN_IN: "minds:provider-sign-in",
    PROVIDER_SIGN_IN_ACK: "minds:provider-sign-in-ack",
    PROVIDER_SIGN_IN_END: "minds:provider-sign-in-end",
    BRING_APP_TO_FRONT: "minds:bring-app-to-front",
    OPEN_SHARE_SETTINGS: "minds:open-share-settings",
    CLOSE_ACTIVE_TAB: "minds:close-active-tab",
    PERMISSION_RESOLUTIONS: "minds:permission-resolutions",
    WORKSPACE_READY: "minds:workspace-ready",
    CHAT_ON_SCREEN: "minds:chat-on-screen",
    PROVIDER_CHOOSER_ON_SCREEN: "minds:provider-chooser-on-screen",
    FIRST_RUN_PROVIDER_STEP: "minds:first-run-provider-step",
    FIRST_RUN_EXIT_COVER_MS: 560,
    FOCUS_CHAT: "minds:focus-chat",
    POP_OUT_WINDOW: "minds:pop-out-window",
    WINDOW_DRAG_STARTED: "minds:window-drag-started",
    WINDOW_DRAG_ENDED: "minds:window-drag-ended",
    DETACHED_WINDOWS: "minds:detached-windows",
    EMBEDDER_CAPABILITIES: "minds:embedder-capabilities",
    REATTACH_WINDOW: "minds:reattach-window",
    TEAR_OUT: "minds:tear-out",
    OPEN_LINK: "minds:open-link",
    OPEN_EXTERNAL: "minds:open-external",
    IMMERSIVE_REQUEST: "minds:immersive-request",
    IMMERSIVE_CHANGED: "minds:immersive-changed",
    OPEN_LOCAL_FILES: "minds:open-local-files",
    OPEN_WORKSPACE_SETTINGS: "minds:open-workspace-settings",
    HIGHLIGHT_CHROME: "minds:highlight-chrome",
    LOCATE_CHROME_ANCHOR: "minds:locate-chrome-anchor",
    CHROME_ANCHOR_BOX: "minds:chrome-anchor-box",
    WORKSPACE_COLOR: "minds:workspace-color",
    REQUEST_MICROPHONE: "minds:request-microphone",
    CHROME_ANCHORS: [
      "workspace-switcher",
      "permissions",
      "settings",
      "share",
      "help",
    ],
    REQUEST_ID_PATTERN,
  } as unknown as Parameters<typeof buildEmbedHandlers>[0]["contract"];
}

const WORKSPACE_AGENT_ID = "agent-ab12";
const SHARE_BOX = { left: 1180, top: -36, width: 72, height: 28 };

function makeHandlers(
  options: {
    canPopOut?: boolean;
    relayAnswer?: ProviderRelayAnswer;
    opensExternalLinks?: boolean;
    canImmerse?: boolean;
    isShared?: boolean;
    workspaceColor?: string | null;
    isMicrophoneHeldBack?: boolean;
  } = {},
) {
  const contract = makeContract();
  const navigations: { path: string; params?: Record<string, string> }[] = [];
  const popupOpens: (string | null)[] = [];
  const acks: string[] = [];
  const ackPayloads: (Record<string, unknown> | undefined)[] = [];
  const sent: { type: string; payload?: Record<string, unknown> }[] = [];
  const relayArms: { flowId: string; url: string }[] = [];
  const relayStops: string[] = [];
  const popoutCalls: unknown[] = [];
  let frontCount = 0;
  const readyAnnouncements: WorkspaceLinkPromises[] = [];
  const reportingAnswers: WorkspaceReporting[] = [];
  const chatsOnScreen: string[] = [];
  let chooserOnScreenCount = 0;
  const providerSteps: boolean[] = [];
  const externalLinks: string[] = [];
  const immersiveRequests: boolean[] = [];
  const highlights: (string | null)[] = [];
  const titlebarWanted: boolean[] = [];
  const helpOpens: [string, string | null][] = [];
  const located: string[] = [];
  let microphoneRequestCount = 0;
  const handlers = buildEmbedHandlers({
    contract,
    navigate: (path, params) => navigations.push({ path, params }),
    openHelp: (workspaceAgentId, errorDetails) =>
      helpOpens.push([workspaceAgentId, errorDetails]),
    sendAck: (type, payload) => {
      acks.push(type);
      ackPayloads.push(payload);
      sent.push({ type, payload });
    },
    bringAppToFront: () => {
      frontCount += 1;
    },
    armProviderRelay: (flowId, url) => {
      relayArms.push({ flowId, url });
      return Promise.resolve(options.relayAnswer ?? { relay: true });
    },
    stopProviderRelay: (flowId) => {
      relayStops.push(flowId);
    },
    workspaceAgentId: () => WORKSPACE_AGENT_ID,
    isSharedWorkspace: () => options.isShared === true,
    openRequestPopup: (requestId) => popupOpens.push(requestId),
    onWorkspaceReady: (promises) => readyAnnouncements.push(promises),
    onReportingKnown: (reporting) => reportingAnswers.push(reporting),
    onChatOnScreen: (chatId) => chatsOnScreen.push(chatId),
    onProviderChooserOnScreen: () => {
      chooserOnScreenCount += 1;
    },
    onFirstRunProviderStep: (isPending) => providerSteps.push(isPending),
    openExternalLink:
      options.opensExternalLinks === true
        ? (url) => externalLinks.push(url)
        : null,
    highlightChrome: (anchor) => highlights.push(anchor),
    setTitlebarWanted: (isWanted) => titlebarWanted.push(isWanted),
    locateChromeAnchor: (anchor) => {
      located.push(anchor);
      return anchor === "share" ? SHARE_BOX : null;
    },
    popout:
      options.canPopOut === true
        ? {
            open: (request) => popoutCalls.push(["open", request]),
            beginDrag: (request) => popoutCalls.push(["drag", request]),
            endDrag: (workspaceId, windowId, isDetached, isCancelled) =>
              popoutCalls.push([
                "ended",
                workspaceId,
                windowId,
                isDetached,
                isCancelled,
              ]),
            detachedWindows: (windows) =>
              popoutCalls.push(["detached", windows]),
          }
        : null,
    immersive:
      options.canImmerse === false
        ? null
        : { request: (on) => immersiveRequests.push(on) },
    currentWorkspaceColor: () => options.workspaceColor ?? null,
    microphone: {
      isHeldBack: () => options.isMicrophoneHeldBack === true,
      request: () => {
        microphoneRequestCount += 1;
      },
    },
  });
  return {
    contract,
    handlers,
    navigations,
    popupOpens,
    acks,
    ackPayloads,
    sent,
    relayArms,
    relayStops,
    popoutCalls,
    frontCount: () => frontCount,
    readyAnnouncements,
    helpOpens,
    reportingAnswers,
    chatsOnScreen,
    chooserOnScreenCount: () => chooserOnScreenCount,
    providerSteps,
    externalLinks,
    immersiveRequests,
    highlights,
    titlebarWanted,
    located,
    microphoneRequestCount: () => microphoneRequestCount,
  };
}

describe("buildEmbedHandlers", () => {
  it("passes on a chat reported on screen, and what the workspace promises to report", () => {
    const { contract, handlers, reportingAnswers, chatsOnScreen } = makeHandlers();
    handlers[contract.CHAT_ON_SCREEN]({ chatId: "agent-0123abcd" });
    expect(chatsOnScreen).toEqual(["agent-0123abcd"]);
    handlers[contract.WORKSPACE_READY]({});
    handlers[contract.WORKSPACE_READY]({ reportsChatOnScreen: true });
    handlers[contract.WORKSPACE_READY]({
      reportsChatOnScreen: true,
      reportsProviderChooserOnScreen: true,
    });
    expect(reportingAnswers).toEqual([
      { reportsChatOnScreen: false, reportsProviderChooserOnScreen: false },
      { reportsChatOnScreen: true, reportsProviderChooserOnScreen: false },
      { reportsChatOnScreen: true, reportsProviderChooserOnScreen: true },
    ]);
  });

  it("passes on the provider chooser reported on screen", () => {
    const { contract, handlers, chooserOnScreenCount } = makeHandlers();
    handlers[contract.PROVIDER_CHOOSER_ON_SCREEN]({});
    expect(chooserOnScreenCount()).toBe(1);
  });

  it("passes on the first run's provider page going up and coming down", () => {
    const { contract, handlers, providerSteps } = makeHandlers();
    handlers[contract.FIRST_RUN_PROVIDER_STEP]({ isPending: true });
    handlers[contract.FIRST_RUN_PROVIDER_STEP]({ isPending: false });
    expect(providerSteps).toEqual([true, false]);
  });

  it("sends a ready workspace its capabilities and no chat ask of its own", () => {
    const { contract, handlers, sent } = makeHandlers();
    handlers[contract.WORKSPACE_READY]({
      reportsChatOnScreen: true,
      reportsProviderChooserOnScreen: true,
    });
    expect(sent.map((entry) => entry.type)).toEqual([
      "minds:embedder-capabilities",
    ]);
  });

  it("reports a workspace's readiness announcement, which is what releases a held chat ask", () => {
    const { contract, handlers, readyAnnouncements, navigations } =
      makeHandlers();
    handlers[contract.WORKSPACE_READY]({});
    expect(readyAnnouncements).toEqual([
      { opensLinks: false, opensCustomSchemeLinks: false },
    ]);
    expect(navigations).toEqual([]);
  });

  it("reads opensLinks and opensCustomSchemeLinks off the announcement, each a promise only when literally true", () => {
    const { contract, handlers, readyAnnouncements } = makeHandlers();
    handlers[contract.WORKSPACE_READY]({ opensLinks: true });
    handlers[contract.WORKSPACE_READY]({ opensLinks: false });
    handlers[contract.WORKSPACE_READY]({ opensLinks: "true" });
    handlers[contract.WORKSPACE_READY]({
      opensLinks: true,
      opensCustomSchemeLinks: true,
    });
    handlers[contract.WORKSPACE_READY]({
      opensLinks: true,
      opensCustomSchemeLinks: "true",
    });
    expect(readyAnnouncements).toEqual([
      { opensLinks: true, opensCustomSchemeLinks: false },
      { opensLinks: false, opensCustomSchemeLinks: false },
      { opensLinks: false, opensCustomSchemeLinks: false },
      { opensLinks: true, opensCustomSchemeLinks: true },
      { opensLinks: true, opensCustomSchemeLinks: false },
    ]);
  });

  it("answers a readiness announcement with what this chrome can do", () => {
    // The workspace's pull-out gesture turns on only where a desktop window
    // can be made; a plain browser says so and the gesture stays off. Each of
    // these chromes has a computer behind it, so none declines a sign-in's relay.
    const browser = makeHandlers();
    browser.handlers[browser.contract.WORKSPACE_READY]({});
    expect(browser.acks).toEqual([browser.contract.EMBEDDER_CAPABILITIES]);
    // Immersive mode needs only the Fullscreen API, so a plain browser offers it too.
    expect(browser.ackPayloads).toEqual([
      {
        canPopOut: false,
        opensExternalLinks: false,
        opensCustomSchemeLinks: false,
        opensLocalFiles: true,
        opensWorkspaceSettings: true,
        showsCoachMarks: true,
        immersive: true,
        opensHelp: true,
        washesFirstRunExit: true,
        declinesProviderRelay: false,
        locatesChromeAnchors: true,
        grantsMicrophoneOnRequest: false,
        drawsContextMenus: true,
      },
    ]);
    const desktop = makeHandlers({ canPopOut: true, opensExternalLinks: true });
    desktop.handlers[desktop.contract.WORKSPACE_READY]({});
    expect(desktop.ackPayloads).toEqual([
      {
        canPopOut: true,
        opensExternalLinks: true,
        opensCustomSchemeLinks: true,
        opensLocalFiles: true,
        opensWorkspaceSettings: true,
        showsCoachMarks: true,
        immersive: true,
        opensHelp: true,
        washesFirstRunExit: true,
        declinesProviderRelay: false,
        locatesChromeAnchors: true,
        grantsMicrophoneOnRequest: false,
        drawsContextMenus: true,
      },
    ]);
    const frameless = makeHandlers({ canImmerse: false });
    frameless.handlers[frameless.contract.WORKSPACE_READY]({});
    expect(frameless.ackPayloads).toEqual([
      {
        canPopOut: false,
        opensExternalLinks: false,
        opensCustomSchemeLinks: false,
        opensLocalFiles: true,
        opensWorkspaceSettings: true,
        showsCoachMarks: true,
        immersive: false,
        opensHelp: true,
        washesFirstRunExit: true,
        declinesProviderRelay: false,
        locatesChromeAnchors: true,
        grantsMicrophoneOnRequest: false,
        drawsContextMenus: true,
      },
    ]);
    // Someone else's workspace is neither pulled out nor given local files,
    // settings or coach marks, whatever the desktop could do for an owned one;
    // its right-clicks still get the native menu.
    const shared = makeHandlers({ canPopOut: true, opensExternalLinks: true, isShared: true });
    shared.handlers[shared.contract.WORKSPACE_READY]({});
    expect(shared.ackPayloads).toEqual([
      {
        canPopOut: false,
        opensExternalLinks: true,
        opensCustomSchemeLinks: true,
        opensLocalFiles: false,
        opensWorkspaceSettings: false,
        showsCoachMarks: false,
        immersive: true,
        opensHelp: true,
        washesFirstRunExit: false,
        declinesProviderRelay: false,
        locatesChromeAnchors: true,
        grantsMicrophoneOnRequest: false,
        drawsContextMenus: true,
      },
    ]);
  });

  it("follows the capabilities with the workspace's color, when the chrome knows one", () => {
    const known = makeHandlers({ workspaceColor: "#3a7bd5" });
    known.handlers[known.contract.WORKSPACE_READY]({});
    expect(known.sent).toEqual([
      {
        type: known.contract.EMBEDDER_CAPABILITIES,
        payload: expect.anything(),
      },
      { type: known.contract.WORKSPACE_COLOR, payload: { hex: "#3a7bd5" } },
    ]);
    const unknown = makeHandlers({ workspaceColor: null });
    unknown.handlers[unknown.contract.WORKSPACE_READY]({});
    expect(unknown.acks).toEqual([unknown.contract.EMBEDDER_CAPABILITIES]);
  });

  it("hands an immersive request on as the flag it carries, synchronously, and not where nothing can immerse", () => {
    const { contract, handlers, immersiveRequests } = makeHandlers();
    handlers[contract.IMMERSIVE_REQUEST]({ windowId: "win-0123", on: true });
    handlers[contract.IMMERSIVE_REQUEST]({ windowId: "win-0123", on: false });
    handlers[contract.IMMERSIVE_REQUEST]({ windowId: "win-0123", on: "true" });
    expect(immersiveRequests).toEqual([true, false, false]);
    const frameless = makeHandlers({ canImmerse: false });
    expect(
      frameless.handlers[frameless.contract.IMMERSIVE_REQUEST],
    ).toBeUndefined();
  });

  it("floats Settings over this workspace at Permissions' Local files when the workspace asks, and answers nothing", () => {
    const { contract, handlers, navigations, sent } = makeHandlers();
    handlers[contract.OPEN_LOCAL_FILES]({});
    expect(navigations).toEqual([
      {
        path: "/settings",
        params: {
          workspace: WORKSPACE_AGENT_ID,
          tab: "workspace",
          group: "permissions",
          perm_section: "local-files",
        },
      },
    ]);
    expect(sent).toEqual([]);
  });

  it("floats Settings over this workspace at the page of its own settings the workspace names, and at General for none or one it does not have", () => {
    const { contract, handlers, navigations, sent } = makeHandlers();
    handlers[contract.OPEN_WORKSPACE_SETTINGS]({ group: "suggestions" });
    handlers[contract.OPEN_WORKSPACE_SETTINGS]({});
    handlers[contract.OPEN_WORKSPACE_SETTINGS]({ group: "a-group-from-a-newer-workspace" });
    // Sharing and Permissions are opened by their own messages, never by this one.
    handlers[contract.OPEN_WORKSPACE_SETTINGS]({ group: "sharing" });
    const at = (group: string) => ({
      path: "/settings",
      params: { workspace: WORKSPACE_AGENT_ID, tab: "workspace", group },
    });
    expect(navigations).toEqual([at("suggestions"), at("general"), at("general"), at("general")]);
    expect(sent).toEqual([]);
  });

  it("hands an external link the workspace could not open itself to main, and ignores it where main cannot open one", () => {
    const desktop = makeHandlers({ opensExternalLinks: true });
    desktop.handlers[desktop.contract.OPEN_EXTERNAL]({
      url: "mailto:someone@example.com",
    });
    expect(desktop.externalLinks).toEqual(["mailto:someone@example.com"]);
    const browser = makeHandlers();
    expect(browser.handlers[browser.contract.OPEN_EXTERNAL]).toBeUndefined();
  });

  it("hands the pull-out asks to main with the mounted workspace's id, and ignores them where nothing can pop out", () => {
    const desktop = makeHandlers({ canPopOut: true });
    const { contract, handlers, popoutCalls } = desktop;
    const size = {
      windowId: "win-0123",
      title: "Notes",
      width: 640,
      height: 480,
    };
    handlers[contract.POP_OUT_WINDOW]({ ...size, extra: "dropped" });
    handlers[contract.WINDOW_DRAG_STARTED]({
      ...size,
      grabX: 12,
      grabY: 8,
      extra: "dropped",
    });
    handlers[contract.WINDOW_DRAG_ENDED]({
      windowId: "win-0123",
      isDetached: true,
      isCancelled: false,
    });
    handlers[contract.WINDOW_DRAG_ENDED]({
      windowId: "win-0123",
      isDetached: false,
      isCancelled: true,
    });
    // A shell that does not say whether it cancelled.
    handlers[contract.WINDOW_DRAG_ENDED]({
      windowId: "win-0123",
      isDetached: false,
    });
    const request = { workspaceId: WORKSPACE_AGENT_ID, ...size };
    expect(popoutCalls).toEqual([
      ["open", request],
      ["drag", { ...request, grabX: 12, grabY: 8 }],
      ["ended", WORKSPACE_AGENT_ID, "win-0123", true, false],
      ["ended", WORKSPACE_AGENT_ID, "win-0123", false, true],
      ["ended", WORKSPACE_AGENT_ID, "win-0123", false, null],
    ]);
    const browser = makeHandlers();
    expect(browser.handlers[browser.contract.POP_OUT_WINDOW]).toBeUndefined();
    expect(
      browser.handlers[browser.contract.WINDOW_DRAG_STARTED],
    ).toBeUndefined();
    expect(
      browser.handlers[browser.contract.WINDOW_DRAG_ENDED],
    ).toBeUndefined();
    expect(browser.handlers[browser.contract.DETACHED_WINDOWS]).toBeUndefined();
  });

  it("reads the detached set as window ids with their titles, dropping off-shape entries", () => {
    const { contract, handlers, popoutCalls } = makeHandlers({
      canPopOut: true,
    });
    handlers[contract.DETACHED_WINDOWS]({
      windows: [
        { windowId: "win-1", title: "A" },
        { windowId: "win-2" },
        "junk",
        { title: "no id" },
      ],
    });
    expect(popoutCalls).toEqual([
      [
        "detached",
        [
          { windowId: "win-1", title: "A" },
          { windowId: "win-2", title: "" },
        ],
      ],
    ]);
  });

  it("opens the review popup on the request the workspace asked to review", () => {
    // The chat card's "Review & respond" must land on THAT request, not on
    // whatever else happens to be pending. Opening the popup is the shell's
    // own navigation (it floats over this workspace, kept mounted), so nothing
    // here routes the base layer away.
    const { contract, handlers, popupOpens, navigations } = makeHandlers();
    handlers[contract.OPEN_REQUEST_MODAL]({ requestId: "evt-9f2c41" });
    expect(popupOpens).toEqual(["evt-9f2c41"]);
    expect(navigations).toEqual([]);
  });

  it("opens the popup on nothing in particular when the id is off-shape", () => {
    const { contract, handlers, popupOpens } = makeHandlers();
    handlers[contract.OPEN_REQUEST_MODAL]({ requestId: "evt-1/../admin" });
    expect(popupOpens).toEqual([null]);
  });

  it("arms the relay for a sign-in and acks whether it is relaying, only once the relay answered", async () => {
    const { contract, handlers, relayArms, sent, navigations } = makeHandlers();
    const url = "https://claude.ai/oauth/authorize?state=s-1";
    handlers[contract.PROVIDER_SIGN_IN]({ url, flowId: "flow-7c" });
    expect(relayArms).toEqual([{ flowId: "flow-7c", url }]);
    await Promise.resolve();
    expect(sent).toEqual([
      { type: contract.PROVIDER_SIGN_IN_ACK, payload: { relay: true } },
    ]);
    expect(navigations).toEqual([]);
  });

  it("acks a sign-in the desktop cannot relay, so the workspace falls back at once", async () => {
    const { contract, handlers, sent } = makeHandlers({
      relayAnswer: { relay: false },
    });
    handlers[contract.PROVIDER_SIGN_IN]({
      url: "https://claude.ai/oauth/authorize",
      flowId: "flow-8d",
    });
    await Promise.resolve();
    expect(sent).toEqual([
      { type: contract.PROVIDER_SIGN_IN_ACK, payload: { relay: false } },
    ]);
  });

  it("acks a refused sign-in with the desktop's reason, so the workspace can tell a taken port", async () => {
    const { contract, handlers, sent } = makeHandlers({
      relayAnswer: { relay: false, reason: "port_taken" },
    });
    handlers[contract.PROVIDER_SIGN_IN]({
      url: "https://claude.ai/oauth/authorize",
      flowId: "flow-3a",
    });
    await Promise.resolve();
    expect(sent).toEqual([
      {
        type: contract.PROVIDER_SIGN_IN_ACK,
        payload: { relay: false, reason: "port_taken" },
      },
    ]);
  });

  it("stops the relay for a sign-in the workspace says has ended", () => {
    const { contract, handlers, relayStops, sent } = makeHandlers();
    handlers[contract.PROVIDER_SIGN_IN_END]({ flowId: "flow-9e" });
    expect(relayStops).toEqual(["flow-9e"]);
    expect(sent).toEqual([]);
  });

  it("acknowledges the AI-keys page only after routing to it", () => {
    // The mint endpoint keys on the workspace id: the coordinate the
    // workspace sent wins (older template code sends its host id, which the
    // page dual-accepts), else the mounted surface's workspace id.
    const { contract, handlers, navigations, acks } = makeHandlers();
    handlers[contract.OPEN_AI_KEYS_PAGE]({});
    expect(navigations).toEqual([
      { path: "/settings/ai-keys", params: { workspace: WORKSPACE_AGENT_ID } },
    ]);
    expect(acks).toEqual([contract.OPEN_AI_KEYS_ACK]);

    handlers[contract.OPEN_AI_KEYS_PAGE]({ hostId: "host-cd34" });
    expect(navigations[1]).toEqual({
      path: "/settings/ai-keys",
      params: { workspace: "host-cd34" },
    });
  });

  it("floats Settings over this workspace at Sharing, on the asking app's page", () => {
    // No ack: with no Imbue Studio chrome present the Share click is simply a no-op.
    const { contract, handlers, navigations, acks } = makeHandlers();
    handlers[contract.OPEN_SHARE_SETTINGS]({ serviceName: "web" });
    expect(navigations).toEqual([
      {
        path: "/settings",
        params: { workspace: WORKSPACE_AGENT_ID, tab: "workspace", group: "sharing", share_target: "web" },
      },
    ]);
    expect(acks).toEqual([]);
  });

  it("lands Sharing on the whole workspace's page when the name is absent or is not a name", () => {
    // The workspace shell's tray share button (the multiplayer spec) is to send the message
    // without a name (contract v13).
    const { contract, handlers, navigations } = makeHandlers();
    handlers[contract.OPEN_SHARE_SETTINGS]({});
    handlers[contract.OPEN_SHARE_SETTINGS]({ serviceName: 7 });
    // No `share_target` at all: an absent target is the whole workspace.
    const wholeWorkspace = {
      path: "/settings",
      params: { workspace: WORKSPACE_AGENT_ID, tab: "workspace", group: "sharing" },
    };
    expect(navigations).toEqual([wholeWorkspace, wholeWorkspace]);
  });

  it("carries a coach mark it draws to Sharing, and opens Sharing bare for any other", () => {
    // A newer workspace naming a mark this chrome lacks still lands on Sharing.
    const { contract, handlers, navigations } = makeHandlers();
    handlers[contract.OPEN_SHARE_SETTINGS]({ coachMark: "mobile-access" });
    handlers[contract.OPEN_SHARE_SETTINGS]({ serviceName: "web", coachMark: "mobile-access" });
    handlers[contract.OPEN_SHARE_SETTINGS]({ coachMark: "a-mark-from-a-newer-workspace" });
    handlers[contract.OPEN_SHARE_SETTINGS]({ coachMark: 7 });
    const sharing = { workspace: WORKSPACE_AGENT_ID, tab: "workspace", group: "sharing" };
    expect(navigations).toEqual([
      { path: "/settings", params: { ...sharing, coach: "mobile-access" } },
      { path: "/settings", params: { ...sharing, share_target: "web", coach: "mobile-access" } },
      { path: "/settings", params: sharing },
      { path: "/settings", params: sharing },
    ]);
  });

  it("keeps the owner-only overlays closed over a shared workspace, still answering the AI-keys request", () => {
    const { contract, handlers, navigations, acks } = makeHandlers({ isShared: true });
    handlers[contract.OPEN_SHARE_SETTINGS]({ serviceName: "web" });
    handlers[contract.OPEN_SHARE_SETTINGS]({ coachMark: "mobile-access" });
    handlers[contract.OPEN_LOCAL_FILES]({});
    handlers[contract.OPEN_WORKSPACE_SETTINGS]({ group: "suggestions" });
    handlers[contract.OPEN_AI_KEYS_PAGE]({});
    expect(navigations).toEqual([]);
    expect(acks).toEqual([contract.OPEN_AI_KEYS_ACK]);
  });

  it("takes the workspace's word on whether it wants the title bar", () => {
    const { contract, handlers, titlebarWanted } = makeHandlers();
    handlers[contract.TITLEBAR_WANTED]({ isWanted: false });
    handlers[contract.TITLEBAR_WANTED]({ isWanted: true });
    expect(titlebarWanted).toEqual([false, true]);
  });

  it("rings the chrome control a tour names, and clears the ring on null or on an anchor it does not know", () => {
    const { contract, handlers, highlights } = makeHandlers();
    handlers[contract.HIGHLIGHT_CHROME]({ anchor: "share" });
    handlers[contract.HIGHLIGHT_CHROME]({ anchor: "help" });
    handlers[contract.HIGHLIGHT_CHROME]({ anchor: null });
    // Unreachable through the real endpoint (the validator rejects it); pins the handler's own fallback.
    handlers[contract.HIGHLIGHT_CHROME]({ anchor: "sidebar" });
    expect(highlights).toEqual(["share", "help", null, null]);
  });

  it("tells the workspace where the chrome control a tour names is drawn, and nothing of an anchor it does not know", () => {
    const { contract, handlers, sent, located } = makeHandlers();
    handlers[contract.LOCATE_CHROME_ANCHOR]({ anchor: "share" });
    handlers[contract.LOCATE_CHROME_ANCHOR]({ anchor: "help" });
    // Unreachable through the real endpoint (the validator rejects it); pins the handler's own guard.
    handlers[contract.LOCATE_CHROME_ANCHOR]({ anchor: "sidebar" });
    expect(located).toEqual(["share", "help"]);
    expect(sent).toEqual([
      { type: contract.CHROME_ANCHOR_BOX, payload: { anchor: "share", box: SHARE_BOX } },
      { type: contract.CHROME_ANCHOR_BOX, payload: { anchor: "help", box: null } },
    ]);
  });

  it("opens help for this workspace with the failure it attached, without opening the popup", () => {
    const {
      contract,
      handlers,
      helpOpens,
      navigations,
      popupOpens,
      frontCount,
    } = makeHandlers();
    handlers[contract.OPEN_HELP]({
      errorDetails: "Docs couldn't save.\n\nHTTP 500",
    });
    handlers[contract.OPEN_HELP]({});
    handlers[contract.OPEN_HELP]({ errorDetails: "" });
    handlers[contract.BRING_APP_TO_FRONT]({});
    expect(helpOpens).toEqual([
      [WORKSPACE_AGENT_ID, "Docs couldn't save.\n\nHTTP 500"],
      [WORKSPACE_AGENT_ID, null],
      [WORKSPACE_AGENT_ID, null],
    ]);
    expect(navigations).toEqual([]);
    expect(popupOpens).toEqual([]);
    expect(frontCount()).toBe(1);
  });
});

describe("openRequestOnceHeld", () => {
  it("opens at once a request the stores hold, and reads nothing", () => {
    const read = vi.fn(() => Promise.resolve());
    const open = vi.fn();

    openRequestOnceHeld("req-1", "agent-1", () => true, { readPendingRequestsNow: read }, () => true, open);

    expect(open).toHaveBeenCalledOnce();
    expect(read).not.toHaveBeenCalled();
  });

  it("opens at once where the feed is sent each request as it is filed, and has nothing to read", () => {
    const open = vi.fn();

    openRequestOnceHeld("req-1", "agent-1", () => false, {}, () => false, open);
    openRequestOnceHeld(
      null,
      "agent-1",
      () => false,
      { readPendingRequestsNow: () => Promise.resolve() },
      () => false,
      open,
    );

    expect(open).toHaveBeenCalledTimes(2);
  });

  it("reads the requests of the card's workspace first for a request the stores do not hold, and opens once they are read", async () => {
    let finishReading: () => void = () => undefined;
    const read = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finishReading = resolve;
        }),
    );
    const open = vi.fn();

    openRequestOnceHeld("req-1", "agent-1", () => false, { readPendingRequestsNow: read }, () => true, open);
    const openedBeforeTheRead = open.mock.calls.length;
    finishReading();
    await Promise.resolve();
    await Promise.resolve();

    expect(read).toHaveBeenCalledWith("agent-1");
    expect(openedBeforeTheRead).toBe(0);
    expect(open).toHaveBeenCalledOnce();
  });

  it("opens all the same when the read fails, so the review says what it could not find", async () => {
    const open = vi.fn();

    openRequestOnceHeld(
      "req-1",
      "agent-1",
      () => false,
      { readPendingRequestsNow: () => Promise.reject(new Error("no")) },
      () => true,
      open,
    );
    await Promise.resolve();
    await Promise.resolve();

    expect(open).toHaveBeenCalledOnce();
  });

  it.each([
    ["answers", () => Promise.resolve()],
    ["fails", () => Promise.reject(new Error("no"))],
  ])("opens nothing when the read %s after the card's workspace left the screen", async (_ending, read) => {
    const open = vi.fn();
    let isShown = true;

    openRequestOnceHeld("req-1", "agent-1", () => false, { readPendingRequestsNow: read }, () => isShown, open);
    isShown = false;
    await Promise.resolve();
    await Promise.resolve();

    expect(open).not.toHaveBeenCalled();
  });
});

describe("fetchPermissionResolutionEntries", () => {
  afterEach(() => {
    // restoreAllMocks does NOT undo vi.stubGlobal; only this does.
    vi.unstubAllGlobals();
  });

  it("maps the wire shape onto entries, drops off-shape rows, and reports failures as null", async () => {
    // Null (not an empty array) on failure: an empty answer would wrongly
    // tell the workspace "asked and none are resolved".
    const requested: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        requested.push(url);
        return new Response(
          JSON.stringify({
            resolutions: [
              { request_id: "evt-1", resolution: "granted" },
              { request_id: "evt-2", resolution: "shredded" },
              { resolution: "denied" },
              { request_id: "evt-3", resolution: "denied" },
            ],
          }),
        );
      }),
    );
    expect(await fetchPermissionResolutionEntries("agent-ab12")).toEqual([
      { requestId: "evt-1", resolution: "granted" },
      { requestId: "evt-3", resolution: "denied" },
    ]);
    expect(requested).toEqual([
      "/ui/api/inbox/resolutions?workspace=agent-ab12",
    ]);

    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("", { status: 500 })),
    );
    expect(await fetchPermissionResolutionEntries("agent-ab12")).toBeNull();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}")),
    );
    expect(await fetchPermissionResolutionEntries("agent-ab12")).toBeNull();
  });
});

describe("pushResolutionSnapshot", () => {
  it("pushes the workspace's verdicts into the frame, and nothing on a failed or empty lookup", async () => {
    // The snapshot is what keeps a rebuilt page from offering Approve/Deny
    // for an already-decided request; a failed lookup must stay silent (the
    // cards then follow the transcript's own resolution notices), and an
    // empty snapshot sends nothing -- there is nothing to flip.
    const entries: PermissionResolutionEntry[] = [
      { requestId: "evt-1", resolution: "granted" },
    ];
    const sends: PermissionResolutionEntry[][] = [];
    await pushResolutionSnapshot(
      async (ws) => (ws === "agent-ab12" ? entries : null),
      (e) => sends.push(e),
      "agent-ab12",
    );
    await pushResolutionSnapshot(
      async () => null,
      (e) => sends.push(e),
      "agent-ab12",
    );
    await pushResolutionSnapshot(
      async () => [],
      (e) => sends.push(e),
      "agent-ab12",
    );
    expect(sends).toEqual([entries]);
  });
});

describe("FrameLinkHandling", () => {
  function makeLinkHandling() {
    const reports: (WorkspaceLinkHandlingReport | null)[] = [];
    const sent: string[] = [];
    const handling = new FrameLinkHandling(
      (report) => reports.push(report),
      (url) => sent.push(url),
    );
    return { handling, reports, sent };
  }

  const WORKSPACE = "agent-0a1b2c3d";
  const LINK = "http://localhost:3000/preview";
  const OPENS_LINKS: WorkspaceLinkPromises = {
    opensLinks: true,
    opensCustomSchemeLinks: false,
  };
  const OPENS_NO_LINKS: WorkspaceLinkPromises = {
    opensLinks: false,
    opensCustomSchemeLinks: false,
  };

  it("tells main what the frame shows, and whether its page promised to open links, custom-scheme ones included", () => {
    const { handling, reports } = makeLinkHandling();
    handling.frameArmed(WORKSPACE, true);
    handling.pageReady(OPENS_LINKS);
    handling.pageReady({ opensLinks: true, opensCustomSchemeLinks: true });
    expect(reports).toEqual([
      {
        workspaceId: WORKSPACE,
        opensLinks: false,
        opensCustomSchemeLinks: false,
      },
      {
        workspaceId: WORKSPACE,
        opensLinks: true,
        opensCustomSchemeLinks: false,
      },
      {
        workspaceId: WORKSPACE,
        opensLinks: true,
        opensCustomSchemeLinks: true,
      },
    ]);
  });

  it("sends a handed-back URL only to a page that announced it opens links", () => {
    // A workspace on an older template announces readiness without the field;
    // main never forwards its popups, and a stray URL still goes nowhere, with a warning.
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const { handling, sent } = makeLinkHandling();
    handling.openLink(LINK);
    handling.frameArmed(WORKSPACE, true);
    handling.openLink(LINK);
    handling.pageReady(OPENS_NO_LINKS);
    handling.openLink(LINK);
    handling.pageReady(OPENS_LINKS);
    handling.openLink(LINK);
    expect(sent).toEqual([LINK]);
    expect(warn.mock.calls.map((call) => String(call[0]))).toEqual([
      `[link-routing] dropped a link main handed back, since no workspace is mounted: ${LINK}`,
      `[link-routing] dropped a link main handed back, since its page has not announced opensLinks: ${LINK}`,
      `[link-routing] dropped a link main handed back, since its page has not announced opensLinks: ${LINK}`,
    ]);
    warn.mockRestore();
  });

  it("forgets the promise when the frame goes to a new page, until that page announces", () => {
    const { handling, reports, sent } = makeLinkHandling();
    handling.frameArmed(WORKSPACE, true);
    handling.pageReady(OPENS_LINKS);
    // A reload (or a new workspace): the page that promised is gone, and a URL
    // sent before the next one listens would be lost.
    handling.frameArmed(WORKSPACE, true);
    handling.openLink(LINK);
    expect(sent).toEqual([]);
    expect(reports.at(-1)).toEqual({
      workspaceId: WORKSPACE,
      opensLinks: false,
      opensCustomSchemeLinks: false,
    });
    handling.pageReady(OPENS_LINKS);
    handling.openLink(LINK);
    expect(sent).toEqual([LINK]);
  });

  it("keeps the promise across a re-arm that leaves the page in place, without reporting again", () => {
    // Every redraw re-arms the frame; only a change is worth an IPC.
    const { handling, reports, sent } = makeLinkHandling();
    handling.frameArmed(WORKSPACE, true);
    handling.pageReady(OPENS_LINKS);
    handling.frameArmed(WORKSPACE, false);
    handling.frameArmed(WORKSPACE, false);
    handling.openLink(LINK);
    expect(sent).toEqual([LINK]);
    expect(reports).toHaveLength(2);
  });

  it("reports no workspace once the frame unmounts, and sends nothing after", () => {
    const { handling, reports, sent } = makeLinkHandling();
    handling.frameArmed(WORKSPACE, true);
    handling.pageReady(OPENS_LINKS);
    handling.unmounted();
    handling.openLink(LINK);
    expect(reports.at(-1)).toBeNull();
    expect(sent).toEqual([]);
  });
});

describe("FrameWorkspaceColor", () => {
  function makeWorkspaceColor() {
    const sent: string[] = [];
    const color = new FrameWorkspaceColor((hex) => sent.push(hex));
    return { color, sent };
  }

  it("sends a new color only to a page that announced it is listening", () => {
    const { color, sent } = makeWorkspaceColor();
    color.colorKnown("#3a7bd5");
    expect(sent).toEqual([]);
    expect(color.pageReady("#3a7bd5")).toBe("#3a7bd5");
    color.colorKnown("#3a7bd5");
    expect(sent).toEqual([]);
    color.colorKnown("#d53a7b");
    color.colorKnown("#d53a7b");
    color.colorKnown(null);
    expect(sent).toEqual(["#d53a7b"]);
  });

  it("forgets what it told a page once the frame goes to a new one, until that page announces", () => {
    const { color, sent } = makeWorkspaceColor();
    color.pageReady("#3a7bd5");
    color.frameNavigated();
    color.colorKnown("#d53a7b");
    expect(sent).toEqual([]);
    // The new page hears the color in its readiness answer, so the same color
    // is not sent again; a later change is.
    expect(color.pageReady("#d53a7b")).toBe("#d53a7b");
    color.colorKnown("#d53a7b");
    color.colorKnown("#3a7bd5");
    expect(sent).toEqual(["#3a7bd5"]);
  });

  it("sends a color the chrome learned after a page announced with none", () => {
    const { color, sent } = makeWorkspaceColor();
    expect(color.pageReady(null)).toBeNull();
    color.colorKnown("#3a7bd5");
    expect(sent).toEqual(["#3a7bd5"]);
  });
});

describe("a workspace's request for the microphone", () => {
  it("tells the workspace the chrome grants the microphone on request only when it held it back from the frame", () => {
    const given = makeHandlers({ isShared: true });
    given.handlers[given.contract.WORKSPACE_READY]({});
    expect(given.ackPayloads.at(-1)).toMatchObject({ grantsMicrophoneOnRequest: false });
    const heldBack = makeHandlers({ isShared: true, isMicrophoneHeldBack: true });
    heldBack.handlers[heldBack.contract.WORKSPACE_READY]({});
    expect(heldBack.ackPayloads.at(-1)).toMatchObject({ grantsMicrophoneOnRequest: true });
  });

  it("asks the user when the microphone was held back from the frame, and otherwise ignores the request", () => {
    const heldBack = makeHandlers({ isShared: true, isMicrophoneHeldBack: true });
    heldBack.handlers[heldBack.contract.REQUEST_MICROPHONE]({});
    expect(heldBack.microphoneRequestCount()).toBe(1);
    const given = makeHandlers({ isShared: true });
    given.handlers[given.contract.REQUEST_MICROPHONE]({});
    expect(given.microphoneRequestCount()).toBe(0);
    expect(given.sent).toEqual([]);
  });
});
