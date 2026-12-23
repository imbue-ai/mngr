import { describe, expect, it } from "vitest";
import {
  BTN_BASE,
  BTN_SIZES,
  BTN_VARIANTS,
  buttonClass,
  INPUT_BASE,
} from "./constants";

describe("buttonClass", () => {
  it("composes base + size + variant in order, matching the JinjaX assembly", () => {
    const cls = buttonClass("secondary", "md", false, "");
    expect(cls.startsWith(BTN_BASE)).toBe(true);
    expect(cls).toContain(BTN_SIZES.md);
    expect(cls).toContain(BTN_VARIANTS.secondary);
    expect(cls).not.toContain("w-full");
  });

  it("makes block buttons full width", () => {
    const cls = buttonClass("primary", "lg", true, "");
    expect(cls).toContain(" w-full");
  });

  it("appends caller extras last so they can override earlier utilities", () => {
    const cls = buttonClass("ghost", "icon", false, "mt-4");
    expect(cls.endsWith(" mt-4")).toBe(true);
  });
});

describe("ported constant strings", () => {
  it("keeps the legacy focus-ring recipe in BTN_BASE", () => {
    expect(BTN_BASE).toContain("focus-visible:outline-accent");
    expect(BTN_BASE).toContain("not-disabled:active:translate-y-px");
  });

  it("gives INPUT_BASE the design system's field: its height, corners, edge and focus ring", () => {
    expect(INPUT_BASE).toContain("[&:is(input,select)]:h-9");
    expect(INPUT_BASE).toContain("rounded-control");
    expect(INPUT_BASE).toContain("border border-default");
    expect(INPUT_BASE).toContain("focus-visible:outline-accent");
    expect(INPUT_BASE).toContain("aria-invalid:border-important");
  });

  it("gives every size the design system's control corners", () => {
    for (const size of Object.values(BTN_SIZES)) {
      expect(size).toContain("rounded-control");
    }
  });

  it("keeps a border on every button variant, so they share one box height", () => {
    for (const variant of Object.values(BTN_VARIANTS)) {
      expect(variant).toContain("border");
    }
  });
});
