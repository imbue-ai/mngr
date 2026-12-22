import m from "mithril";
import { describe, expect, it } from "vitest";
import { allText, classTokensOf, collectVnodes } from "../../testing";
import type { AnyVnode } from "../../testing";
import { cardTitleRow } from "./CardHead";

describe("cardTitleRow", () => {
  it("is a 56px row with the icon left of the label and a hairline below", () => {
    // Report a bug and the notification feed are one anchored window shown
    // two ways, so a switch between them must keep one header line.
    const nodes = collectVnodes(cardTitleRow("bug", "Ran into a bug?", false));
    const rowClasses = classTokensOf(nodes[0]);
    expect(rowClasses).toContain("h-[56px]");
    expect(rowClasses).toContain("border-b");

    const heading = nodes.find((node) => node.tag === "h1");
    expect(heading).toBeDefined();
    expect(classTokensOf(heading as AnyVnode)).toContain("type-label");
    const icon = collectVnodes((heading as AnyVnode).children).find((node) => node.attrs?.name !== undefined);
    expect(icon?.attrs?.name).toBe("bug");
    expect(allText(heading)).toContain("Ran into a bug?");
  });

  it("starts 16px in on a phone, over the first tab of a phone card's band, and 12px in elsewhere", () => {
    expect(classTokensOf(collectVnodes(cardTitleRow("bug", "Ran into a bug?", true))[0])).toContain("px-4");
    expect(classTokensOf(collectVnodes(cardTitleRow("bug", "Ran into a bug?", false))[0])).toContain("px-3");
  });

  it("puts a trailing control at the row's end, clear of the close X, and further clear of a phone's Close", () => {
    const trailing = m("button", { id: "trailing" }, "Clear all");
    const wide = collectVnodes(cardTitleRow("bell", "Notifications", false, trailing));
    expect(classTokensOf(wide[0])).toEqual(expect.arrayContaining(["justify-between", "pl-3", "pr-12"]));
    expect(wide.some((node) => node.attrs?.id === "trailing")).toBe(true);

    const phone = collectVnodes(cardTitleRow("bell", "Notifications", true, trailing));
    expect(classTokensOf(phone[0])).toEqual(expect.arrayContaining(["justify-between", "pl-4", "pr-24"]));
  });
});
