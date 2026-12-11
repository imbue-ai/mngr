// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";
import { chromeAnchorBox } from "./chrome-anchors";

/** Give an element the box jsdom does not compute; null for one that is not drawn, whose box has no size. */
function laidOut(element: Element, box: { left: number; top: number; width: number; height: number } | null): void {
  const rect = DOMRect.fromRect(box === null ? {} : { x: box.left, y: box.top, width: box.width, height: box.height });
  element.getBoundingClientRect = () => rect;
}

/** The workspace frame, under a 44px bar, at the window's left edge. */
function frameUnderBar(): HTMLIFrameElement {
  const frame = document.createElement("iframe");
  document.body.append(frame);
  laidOut(frame, { left: 0, top: 44, width: 1440, height: 856 });
  return frame;
}

function control(id: string, box: { left: number; top: number; width: number; height: number } | null): void {
  const button = document.createElement("button");
  button.id = id;
  document.body.append(button);
  laidOut(button, box);
}

afterEach(() => {
  document.body.replaceChildren();
});

describe("chromeAnchorBox", () => {
  it("measures the control an anchor names in the frame's own viewport, above it for the bar's", () => {
    const frame = frameUnderBar();
    control("share-btn", { left: 1356, top: 8, width: 72, height: 28 });
    control("settings-btn", { left: 1320, top: 8, width: 28, height: 28 });

    expect(chromeAnchorBox("share", frame)).toEqual({ left: 1356, top: -36, width: 72, height: 28 });
    expect(chromeAnchorBox("permissions", frame)).toEqual({ left: 1320, top: -36, width: 28, height: 28 });
    expect(chromeAnchorBox("settings", frame)).toEqual(chromeAnchorBox("permissions", frame));

    // A frame set in from the window's left edge moves a control's left in its viewport by as much.
    laidOut(frame, { left: 100, top: 44, width: 1340, height: 856 });
    expect(chromeAnchorBox("share", frame)).toEqual({ left: 1256, top: -36, width: 72, height: 28 });
  });

  it("finds nothing for a control the chrome does not draw, or does not have", () => {
    const frame = frameUnderBar();
    control("help-toggle", null);

    expect(chromeAnchorBox("help", frame)).toBeNull();
    expect(chromeAnchorBox("workspace-switcher", frame)).toBeNull();
  });
});
