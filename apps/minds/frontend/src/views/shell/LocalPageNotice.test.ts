import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests, registerAppContext } from "../../app-context";
import type { AppContext } from "../../app-context";
import { HealthStore } from "../../models/health";
import type { EnvironmentCondition } from "../../models/health";
import { Button } from "../components/Button";
import { LocalPageNotice } from "./LocalPageNotice";
import * as current from "../../platform/current";
import { getPlatform } from "../../platform/current";
import type { PlatformNotice } from "../../platform/notices";
import type { AnyVnode } from "../../testing";
import { allText, attrsOf, collectVnodes, renderRoot } from "../../testing";

afterEach(() => {
  clearAppContextForTests();
  vi.unstubAllGlobals();
});

/** Register a context carrying nothing but the health store this notice reads. */
function noticeFor(environment: EnvironmentCondition, isDeviceConditionShown = false): string {
  const health = new HealthStore();
  health.applyEnvironmentMessage({ type: "environment", state: environment });
  registerAppContext({ stores: { health }, shell: {} } as unknown as AppContext);
  // The bridge resolves window.mindsNative on every call, and vitest's node
  // environment has no window at all.
  vi.stubGlobal("window", {});
  return allText(renderRoot(LocalPageNotice, { isDeviceConditionShown }));
}

describe("LocalPageNotice", () => {
  it("names the device's condition on a page that has no band to carry it", () => {
    // A hub page is where a user who opened Imbue Studio on a dead network actually
    // is, and it has no machine behind it -- so the app-level reading is the
    // only thing that can speak, and this component's one line is what hands it
    // over. The copy selection itself is notice-band.ts's own business.
    expect(noticeFor("OFFLINE")).toContain("No network connection.");
    expect(noticeFor("SSH_BLOCKED")).toContain("This network won't let Imbue Studio reach your workspaces. Try a different network.");
  });

  it("leaves the device's condition to a page that says it itself", () => {
    expect(noticeFor("SSH_BLOCKED", true)).toBe("");
  });

  it("says nothing about a device with no trouble to report, or none measured yet", () => {
    expect(noticeFor("NONE")).toBe("");
    expect(noticeFor("UNKNOWN")).toBe("");
  });
});

describe("LocalPageNotice with something of the platform's own to say", () => {
  const reloads: number[] = [];
  const behind = {
    key: "page-behind",
    variant: "warn" as const,
    message: "A newer version of this page is available.",
    action: { label: "Reload", run: () => reloads.push(1) },
  };

  /** The notice on a platform that says `notices`, on a device in `environment`. */
  function noticeWith(notices: readonly PlatformNotice[], environment: EnvironmentCondition): AnyVnode {
    const health = new HealthStore();
    health.applyEnvironmentMessage({ type: "environment", state: environment });
    registerAppContext({ stores: { health }, shell: {} } as unknown as AppContext);
    vi.stubGlobal("window", {});
    const real = getPlatform();
    vi.spyOn(current, "getPlatform").mockReturnValue(
      Object.create(real, { notices: { value: { current: () => notices } } }) as typeof real,
    );
    return renderRoot(LocalPageNotice, { isDeviceConditionShown: false });
  }

  afterEach(() => {
    vi.restoreAllMocks();
    reloads.length = 0;
  });

  it("says it on a hub page, with the notice's own action", () => {
    const root = noticeWith([behind], "NONE");

    expect(allText(root)).toContain("A newer version of this page is available.");
    const button = collectVnodes(root).find((node) => node.tag === Button);
    (attrsOf(button as AnyVnode).onclick as () => void)();
    expect(reloads).toEqual([1]);
  });

  it("leaves the place to a condition of the app's own while one holds", () => {
    const root = noticeWith([behind], "OFFLINE");

    expect(allText(root)).toContain("No network connection.");
    expect(allText(root)).not.toContain("A newer version");
  });

  it("says nothing where the platform has nothing to say", () => {
    expect(allText(noticeWith([], "NONE"))).toBe("");
  });
});
