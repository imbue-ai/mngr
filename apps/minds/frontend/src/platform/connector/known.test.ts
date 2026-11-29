import { describe, expect, it } from "vitest";
import { knownOr } from "./known";

const STATES = ["invited", "accepted", "declined"] as const;

describe("knownOr", () => {
  it("keeps a value the front end was built with", () => {
    expect(knownOr("accepted", STATES)).toBe("accepted");
  });

  it("answers unknown for a value a newer connector added, and for anything that is not a string", () => {
    expect(knownOr("paused", STATES)).toBe("unknown");
    expect(knownOr(null, STATES)).toBe("unknown");
    expect(knownOr(3, STATES)).toBe("unknown");
  });
});
