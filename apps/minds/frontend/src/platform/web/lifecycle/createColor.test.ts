// The cases of imbue/minds/desktop_client/workspace_color_test.py for the
// colour a create suggests.

import { describe, expect, it } from "vitest";
import { pickCreateColor, WORKSPACE_PALETTE } from "./createColor";

const [COURAGE, CONFUSION, ENVY] = WORKSPACE_PALETTE;

describe("pickCreateColor", () => {
  it("suggests the palette's first colour for the first workspace", () => {
    expect(pickCreateColor([])).toBe(COURAGE);
  });

  it("walks the palette in order", () => {
    expect(pickCreateColor([COURAGE])).toBe(CONFUSION);
    expect(pickCreateColor([COURAGE, CONFUSION])).toBe(ENVY);
  });

  it("goes around the palette again once every colour is worn", () => {
    const everyColorOnce = [...WORKSPACE_PALETTE];
    expect(pickCreateColor(everyColorOnce)).toBe(COURAGE);
    expect(pickCreateColor([...everyColorOnce, COURAGE])).toBe(CONFUSION);
    expect(pickCreateColor([...everyColorOnce, ...everyColorOnce])).toBe(
      COURAGE,
    );
  });

  it("brings back the colour a destroyed workspace wore", () => {
    const worn = WORKSPACE_PALETTE.filter((entry) => entry !== ENVY);
    expect(pickCreateColor(worn)).toBe(ENVY);
  });

  it("counts a colour outside the palette for no entry", () => {
    expect(pickCreateColor(["#123456"])).toBe(COURAGE);
  });

  it("compares colours without regard to case", () => {
    expect(pickCreateColor([COURAGE.toUpperCase()])).toBe(CONFUSION);
  });
});
