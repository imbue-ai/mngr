// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";
import { takeFocusFromFrame } from "./frame-focus";

afterEach(() => {
  document.body.replaceChildren();
});

function focusedFrame(): HTMLIFrameElement {
  const frame = document.createElement("iframe");
  document.body.append(frame);
  frame.focus();
  expect(document.activeElement).toBe(frame);
  return frame;
}

function focusedFieldIn(parent: HTMLElement): HTMLInputElement {
  const field = document.createElement("input");
  parent.append(field);
  field.focus();
  expect(document.activeElement).toBe(field);
  return field;
}

function overlay(): HTMLDivElement {
  const opened = document.createElement("div");
  document.body.append(opened);
  return opened;
}

describe("takeFocusFromFrame", () => {
  it("takes focus from a frame that holds it, and gives it back", () => {
    const frame = focusedFrame();

    const giveBack = takeFocusFromFrame(document);

    expect(document.activeElement).toBe(document.body);
    giveBack?.(overlay());
    expect(document.activeElement).toBe(frame);
  });

  it("gives focus back from a field of what is closing, which would leave with it", () => {
    const frame = focusedFrame();
    const giveBack = takeFocusFromFrame(document);
    const closing = overlay();
    focusedFieldIn(closing);

    giveBack?.(closing);

    expect(document.activeElement).toBe(frame);
  });

  it("leaves focus where it went meanwhile on the page", () => {
    focusedFrame();
    const giveBack = takeFocusFromFrame(document);
    const field = focusedFieldIn(document.body);

    giveBack?.(overlay());

    expect(document.activeElement).toBe(field);
  });

  it("gives nothing back to a frame that has left the page", () => {
    const frame = focusedFrame();
    const giveBack = takeFocusFromFrame(document);
    frame.remove();

    giveBack?.(overlay());

    expect(document.activeElement).toBe(document.body);
  });

  it("does nothing when no frame holds focus", () => {
    const field = focusedFieldIn(document.body);

    expect(takeFocusFromFrame(document)).toBeNull();
    expect(document.activeElement).toBe(field);
  });
});
