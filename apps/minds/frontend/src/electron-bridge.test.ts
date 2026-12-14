// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { isBrowserSwitcherChord } from "./electron-bridge";

describe("isBrowserSwitcherChord", () => {
  it("refuses a keydown that carries no key, as Chromium sends for a datalist or autofill pick", () => {
    expect(isBrowserSwitcherChord(new Event("keydown") as KeyboardEvent)).toBe(
      false,
    );
  });
});
