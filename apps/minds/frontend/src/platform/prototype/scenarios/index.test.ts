import { describe, expect, it } from "vitest";
import {
  SCENARIO_CATEGORIES,
  SCENARIOS,
  categoryOf,
  scenariosIn,
} from "./index";

describe("the picker's categories", () => {
  it("list every scenario exactly once", () => {
    const listed = SCENARIO_CATEGORIES.flatMap(scenariosIn).map(
      (scenario) => scenario.id,
    );
    expect([...listed].sort()).toEqual(
      SCENARIOS.map((scenario) => scenario.id).sort(),
    );
  });

  it("put every group in one category", () => {
    const groups = SCENARIO_CATEGORIES.flatMap((category) => category.groups);
    expect(new Set(groups).size).toBe(groups.length);
    for (const scenario of SCENARIOS)
      expect(categoryOf(scenario).groups).toContain(scenario.group);
  });

  it("name only groups some scenario is in", () => {
    const used = new Set(SCENARIOS.map((scenario) => scenario.group));
    for (const category of SCENARIO_CATEGORIES)
      for (const group of category.groups) expect(used).toContain(group);
  });
});
