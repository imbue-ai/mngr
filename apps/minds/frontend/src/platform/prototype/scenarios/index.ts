// Every state of the outer app the prototype shows, one module per surface,
// in the order the picker lists them.

import type { RouteTable } from "../fakeBackend";
import type { Scenario, Surface } from "../scenario";
import { CREATE_SURFACE } from "./create";
import { HOME_SURFACE } from "./home";
import { SETTINGS_SURFACE } from "./settings";
import { SHELL_SURFACE } from "./shell";
import { STYLEGUIDE_SURFACE } from "./styleguide";

const SURFACES: Surface[] = [HOME_SURFACE, SHELL_SURFACE, CREATE_SURFACE, SETTINGS_SURFACE, STYLEGUIDE_SURFACE];

export const SCENARIOS: Scenario[] = SURFACES.flatMap((surface) => surface.scenarios);

export const SURFACE_ANSWERS: RouteTable[] = SURFACES.map((surface) => surface.answers);

/** A tab of the picker: the groups of states it lists, in this order. */
export interface ScenarioCategory {
  label: string;
  groups: string[];
}

export const SCENARIO_CATEGORIES: ScenarioCategory[] = [
  { label: "Home", groups: ["Home", "Home: cards", "Home: shared with me"] },
  { label: "Workspace", groups: ["Workspace pages", "Windows"] },
  { label: "Window & notices", groups: ["Titlebar", "Menus", "Notices", "Overlays"] },
  { label: "Create", groups: ["Create", "Template and app links"] },
  { label: "Creating progress", groups: ["Creating"] },
  { label: "First run", groups: ["First run", "AI keys"] },
  { label: "Settings", groups: ["Settings", "Workspace options"] },
  { label: "Requests & help", groups: ["Requests", "Help"] },
  { label: "Styleguide", groups: ["Styleguide"] },
];

/** The category that lists a scenario's group. Every group is in exactly one, which index.test.ts holds. */
export function categoryOf(scenario: Scenario): ScenarioCategory {
  const category = SCENARIO_CATEGORIES.find((candidate) => candidate.groups.includes(scenario.group));
  if (category === undefined) throw new Error(`No picker category lists the group "${scenario.group}"`);
  return category;
}

/** A category's scenarios, in the order its groups are listed. */
export function scenariosIn(category: ScenarioCategory): Scenario[] {
  return category.groups.flatMap((group) => SCENARIOS.filter((scenario) => scenario.group === group));
}

export function scenarioById(id: string): Scenario {
  return SCENARIOS.find((scenario) => scenario.id === id) ?? SCENARIOS[0];
}
