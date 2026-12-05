// The This computer panel: the switch that lets agents run commands here, the
// warning that stands between flipping it on and writing it, this computer's
// resource warnings, and its providers.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearAppContextForTests,
  registerAppContext,
} from "../../../app-context";
import { createEmptyStores } from "../../../models/boot";
import { DeviceResourcesStore } from "../../../models/deviceResources";
import { SettingsModel } from "../../../models/settings";
import type { PlatformAdapter } from "../../../platform/adapter";
import { ShellState } from "../../shell/shell-state";
import { localConnectionEntry, localProvidersEntry, providersMessage, rowOrder } from "./Providers.testing";
import { studioSettingsPanel } from "./SettingsSections";
import { REMOTE_EXECUTION_CONSEQUENCES } from "../../components/RemoteExecutionWarning";
import type { AnyVnode } from "../../../testing";
import {
  allText,
  attrsOf,
  byId,
  collectVnodes,
  deviceResourcesWireView,
  jsonResponse,
  platformOverFetch,
  renderDeep,
  settingsOverview,
  settle,
  withAttr,
  withCapabilities,
} from "../../../testing";

// The adapter the panel finds as the running app's, which says whether the user has providers of their own.
const running = vi.hoisted(() => ({
  platform: null as PlatformAdapter | null,
}));
vi.mock("../../../platform/current", async (importOriginal) => {
  const original = await importOriginal<typeof import("../../../platform/current")>();
  return { getPlatform: () => running.platform ?? original.getPlatform() };
});

/** A window on `accountId` as the panel finds it: the app's stores, with `deviceResources` in place of the
 * resources store when one is given. */
function registerWindow(accountId = "user-7", deviceResources?: DeviceResourcesStore): ShellState {
  const stores = { ...createEmptyStores(), ...(deviceResources === undefined ? {} : { deviceResources }) };
  const shell = new ShellState(stores);
  shell.accountId = accountId;
  registerAppContext({ stores, shell });
  return shell;
}

beforeEach(() => {
  registerWindow();
});

afterEach(() => {
  clearAppContextForTests();
  vi.unstubAllGlobals();
  running.platform = null;
});

interface Harness {
  model: SettingsModel;
  requests: { url: string; init: RequestInit | undefined }[];
  render: () => AnyVnode;
}

function harness(isAllowed: boolean): Harness {
  const requests: { url: string; init: RequestInit | undefined }[] = [];
  const fetchImpl = (async (url: string, init?: RequestInit) => {
    requests.push({ url, init });
    return jsonResponse({ version: "v-two" });
  }) as unknown as typeof fetch;
  const model = new SettingsModel(platformOverFetch(fetchImpl), () => {});
  model.overview = settingsOverview({
    allow_agent_command_execution: isAllowed,
    remote_execution_version: "v-one",
  });
  model.activeSection = "this-computer";
  return {
    model,
    requests,
    render: () =>
      renderDeep(studioSettingsPanel(model)) as AnyVnode,
  };
}

function remoteExecutionSwitch(root: AnyVnode): AnyVnode {
  const control = byId(root, "remote-execution-switch");
  if (control === undefined) throw new Error("the switch is not drawn");
  return control;
}

describe("the This computer panel", () => {
  it("draws the switch off by default and says it is this device's alone", () => {
    const { render } = harness(false);

    const root = render();

    expect(allText(root)).toContain("Applies to this device only");
    expect(attrsOf(remoteExecutionSwitch(root))["aria-checked"]).toBe("false");
    expect(byId(root, "remote-execution-warning-banner")).toBeUndefined();
  });

  it("opens the warning on flipping the switch on, writing nothing yet", async () => {
    const { model, requests, render } = harness(false);

    (attrsOf(remoteExecutionSwitch(render())).onclick as () => void)();
    await settle();

    expect(model.isRemoteExecutionWarningOpen).toBe(true);
    expect(requests).toEqual([]);
    const root = render();
    expect(byId(root, "remote-execution-warning-banner")).toBeDefined();
    const consequences = allText(
      byId(root, "remote-execution-warning-consequences"),
    );
    for (const consequence of REMOTE_EXECUTION_CONSEQUENCES) {
      expect(consequences).toContain(consequence);
    }
    expect(
      attrsOf(byId(root, "remote-execution-confirm") as AnyVnode).disabled,
    ).toBe(true);
  });

  it("writes the switch only once the acknowledgement is ticked and the warning confirmed", async () => {
    const { model, requests, render } = harness(false);
    model.requestAgentCommandExecution(true);

    await model.confirmRemoteExecutionWarning();
    expect(requests).toEqual([]);

    model.isRemoteExecutionAcknowledged = true;
    await model.confirmRemoteExecutionWarning();
    await settle();

    expect(requests).toHaveLength(1);
    expect(requests[0].url).toBe("/ui/api/settings/remote-execution");
    const init = requests[0].init as RequestInit;
    expect((init.headers as Record<string, string>)["If-Match"]).toBe("v-one");
    expect(JSON.parse(String(init.body))).toEqual({
      allow_agent_command_execution: true,
    });
    expect(model.isRemoteExecutionWarningOpen).toBe(false);
    expect(model.overview?.allow_agent_command_execution).toBe(true);
    expect(model.overview?.remote_execution_version).toBe("v-two");
    expect(attrsOf(remoteExecutionSwitch(render()))["aria-checked"]).toBe(
      "true",
    );
  });

  it("cancelling the warning leaves the switch off and writes nothing", () => {
    const { model, requests, render } = harness(false);
    model.requestAgentCommandExecution(true);
    model.isRemoteExecutionAcknowledged = true;

    (
      attrsOf(byId(render(), "remote-execution-cancel") as AnyVnode)
        .onclick as () => void
    )();

    expect(model.isRemoteExecutionWarningOpen).toBe(false);
    expect(requests).toEqual([]);
    expect(attrsOf(remoteExecutionSwitch(render()))["aria-checked"]).toBe(
      "false",
    );
  });

  it("flipping the switch off writes at once, with no warning", async () => {
    const { model, requests, render } = harness(true);

    (attrsOf(remoteExecutionSwitch(render())).onclick as () => void)();
    await settle();

    expect(model.isRemoteExecutionWarningOpen).toBe(false);
    expect(requests).toHaveLength(1);
    expect(JSON.parse(String((requests[0].init as RequestInit).body))).toEqual({
      allow_agent_command_execution: false,
    });
    expect(model.overview?.allow_agent_command_execution).toBe(false);
  });

  it("says what is in force while the switch is on", () => {
    const { render } = harness(true);

    const root = render();

    expect(
      collectVnodes(root).some(
        (vnode) => attrsOf(vnode).id === "remote-execution-on-notice",
      ),
    ).toBe(true);
    expect(allText(root)).toContain(
      "can run any command on this computer as you",
    );
  });
});

describe("the This computer panel's resource warnings", () => {
  function renderWith(view: ReturnType<typeof deviceResourcesWireView>): AnyVnode {
    const store = new DeviceResourcesStore(platformOverFetch(async () => jsonResponse(view)));
    store.applyMessage({ view });
    registerWindow("user-7", store);
    return harness(false).render();
  }

  it("shows each resource's current use above its warning, and offers no gauge", () => {
    const root = renderWith(deviceResourcesWireView());
    const text = allText(root);
    expect(text).toContain("Resource warnings");
    expect(text).toContain("400 GB of 500 GB disk");
    expect(text).toContain("12 GB of 16 GB RAM");
    expect(text).toContain("25% of CPU");
    expect(text).not.toContain("gauge");
    expect(byId(root, "device-warning-disk-switch")).toBeDefined();
    expect(byId(root, "device-warning-visibility-switch")).toBeUndefined();
  });

  it("names a standing warning beside its resource", () => {
    const root = renderWith(
      deviceResourcesWireView({
        alerts: [{ resource: "disk", severity: "warning", headline: "Disk space is low", detail: "8.0 GB left" }],
      }),
    );
    expect(allText(root)).toContain("! Disk space is low");
  });
});

describe("the This computer panel's providers", () => {
  const KEPT_HERE = localConnectionEntry();

  /** The panel in a window on `accountId` that was sent this computer's resource readings and the providers
   * frame every window is sent. */
  function renderIn(accountId: string): AnyVnode {
    const view = deviceResourcesWireView();
    const resources = new DeviceResourcesStore(platformOverFetch(async () => jsonResponse(view)));
    resources.applyMessage({ view });
    registerWindow(accountId, resources).stores.providers.applyProvidersMessage(
      providersMessage({ accounts: [localProvidersEntry([KEPT_HERE])] }),
    );
    return harness(false).render();
  }

  it("ends with this computer's own providers and the local account's connections, under the resource warnings", () => {
    const root = renderIn("user-7");
    const section = byId(root, "computer-providers");
    if (section === undefined) throw new Error("the providers are not drawn");

    expect(allText(section)).toContain("Providers");
    expect(allText(section)).toContain(
      "Where workspaces can run from this computer, whichever account a window shows.",
    );
    // Each row is drawn once by its card, which carries the row's name.
    expect(rowOrder(section)).toEqual(["docker", "lima", KEPT_HERE.instance]);
    expect(allText(section)).toContain("Connections on this computer only");
    expect(allText(section)).toContain("kept here");
    expect(byId(section, "computer-add-connection")).toBeDefined();
    const text = allText(root);
    expect(text.indexOf("Resource warnings")).toBeGreaterThan(-1);
    expect(text.indexOf("Where workspaces can run from this computer")).toBeGreaterThan(
      text.indexOf("Resource warnings"),
    );
  });

  it("draws the same providers in the local account's window as in an account's", () => {
    const inAccountWindow = allText(byId(renderIn("user-7"), "computer-providers"));
    clearAppContextForTests();

    const inLocalWindow = allText(byId(renderIn("local"), "computer-providers"));

    expect(inLocalWindow).toBe(inAccountWindow);
    expect(inLocalWindow).toContain("kept here");
  });

  it("draws no providers before any providers frame has arrived, and the rest of the panel as it was", () => {
    const root = harness(false).render();

    expect(byId(root, "computer-providers")).toBeUndefined();
    expect(byId(root, "remote-execution-switch")).toBeDefined();
  });

  it("draws no providers on a platform where the user has none of their own", () => {
    running.platform = withCapabilities(platformOverFetch(async () => jsonResponse({})), { hasLocalProviders: false });

    const root = renderIn("user-7");

    expect(byId(root, "computer-providers")).toBeUndefined();
    expect(withAttr(root, "data-provider-name")).toEqual([]);
    expect(allText(root)).not.toContain("Connections on this computer only");
    expect(byId(root, "remote-execution-switch")).toBeDefined();
  });
});
