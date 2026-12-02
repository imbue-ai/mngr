import { describe, expect, it } from "vitest";
import { accountLabel, compareAccountsForDisplay, compareText, DEFAULT_ACCOUNT } from "./accounts";

describe("accountLabel", () => {
  it("names the unnamed default account, and every other account by its own name", () => {
    expect(accountLabel(DEFAULT_ACCOUNT)).toBe("Default account");
    expect(accountLabel("alice@example.com")).toBe("alice@example.com");
  });
});

describe("compareAccountsForDisplay", () => {
  it("orders named accounts alphabetically whatever their case, the unnamed default last", () => {
    const accounts = ["zoe@x", DEFAULT_ACCOUNT, "Bob@x", "alice@x"];

    expect([...accounts].sort(compareAccountsForDisplay)).toEqual(["alice@x", "Bob@x", "zoe@x", DEFAULT_ACCOUNT]);
  });
});

describe("compareText", () => {
  it("orders by code point, so every capital precedes every lowercase letter", () => {
    expect(["b", "a", "B", "A"].sort(compareText)).toEqual(["A", "B", "a", "b"]);
    expect(compareText("same", "same")).toBe(0);
  });
});
