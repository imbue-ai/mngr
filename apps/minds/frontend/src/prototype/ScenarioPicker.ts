// The panel floating over the prototype: which state the app is in, and the
// way to the next one. The states are split into categories, one tab each,
// and a search finds one in any of them. Choosing a scenario reloads the page,
// so each one boots as the app would with that state, not as a change from
// the last.

import m from "mithril";
import type { PrototypeBoot } from "../platform/current.prototype";
import { AS_THE_STATE_HAS_IT, GLOBAL_CONTROLS } from "../platform/prototype/controls";
import type { Scenario } from "../platform/prototype/scenario";
import type { ScenarioCategory } from "../platform/prototype/scenarios";
import { SCENARIO_CATEGORIES, SCENARIOS, categoryOf, scenariosIn } from "../platform/prototype/scenarios";
import type { PrototypeChrome, PrototypeSession, PrototypeTheme } from "../platform/prototype/session";
import { linkTo, writeSession } from "../platform/prototype/session";

const CHROME_LABELS: Record<PrototypeChrome, string> = {
  mac: "macOS",
  windows: "Windows / Linux (drawn buttons)",
  "linux-native-frame": "Linux (native frame)",
  browser: "Plain browser",
};

interface PickerAttrs {
  boot: PrototypeBoot;
}

function reloadWith(session: PrototypeSession): void {
  writeSession(session);
  // Without the query: a `?scenario=` link chose only the first scenario.
  window.location.assign(window.location.pathname);
}

/** The scenario `offset` places from the one shown, within its category. */
function step(session: PrototypeSession, offset: number): void {
  const current = SCENARIOS.find((scenario) => scenario.id === session.scenarioId) ?? SCENARIOS[0];
  const members = scenariosIn(categoryOf(current));
  const next = members[(members.indexOf(current) + offset + members.length) % members.length];
  reloadWith({ ...session, scenarioId: next.id });
}

/** The first scenario of the category `offset` places from the one shown. */
function stepCategory(session: PrototypeSession, offset: number): void {
  const current = SCENARIOS.find((scenario) => scenario.id === session.scenarioId) ?? SCENARIOS[0];
  const count = SCENARIO_CATEGORIES.length;
  const next = SCENARIO_CATEGORIES[(SCENARIO_CATEGORIES.indexOf(categoryOf(current)) + offset + count) % count];
  reloadWith({ ...session, scenarioId: scenariosIn(next)[0].id });
}

/** Scenarios under their group's heading, in the order given. */
function byGroup(scenarios: Scenario[]): Map<string, Scenario[]> {
  const grouped = new Map<string, Scenario[]>();
  for (const scenario of scenarios) grouped.set(scenario.group, [...(grouped.get(scenario.group) ?? []), scenario]);
  return grouped;
}

/** Every scenario whose group and label hold each word of the query. */
function matching(query: string): Scenario[] {
  const words = query.toLowerCase().split(/\s+/).filter((word) => word !== "");
  return SCENARIO_CATEGORIES.flatMap(scenariosIn).filter((scenario) => {
    const text = `${scenario.group} ${scenario.label}`.toLowerCase();
    return words.every((word) => text.includes(word));
  });
}

function onKeyDown(session: PrototypeSession, event: KeyboardEvent): void {
  // Alt+arrows step through the states without reaching for the panel: left
  // and right within the category, up and down between categories.
  if (!event.altKey || event.metaKey || event.ctrlKey) return;
  if (event.key === "ArrowRight") step(session, 1);
  if (event.key === "ArrowLeft") step(session, -1);
  if (event.key === "ArrowDown") stepCategory(session, 1);
  if (event.key === "ArrowUp") stepCategory(session, -1);
}

/** A section's name above it: small, gray and lowercase. */
function sectionLabel(text: string): m.Vnode {
  return m("span", { class: "text-[13px] leading-4 text-tertiary lowercase" }, text);
}

/** The dropdown of categories, each with its count; choosing one only lists its states. */
function categorySelect(
  shown: ScenarioCategory,
  select: string,
  onChoose: (category: ScenarioCategory) => void,
): m.Vnode {
  return m(
    "select",
    {
      class: select,
      "aria-label": "Category",
      value: shown.label,
      onchange: (event: Event) => {
        const label = (event.target as HTMLSelectElement).value;
        const category = SCENARIO_CATEGORIES.find((candidate) => candidate.label === label);
        if (category !== undefined) onChoose(category);
      },
    },
    SCENARIO_CATEGORIES.map((category) =>
      m("option", { value: category.label }, `${category.label} (${scenariosIn(category).length})`),
    ),
  );
}

/** One state: its number in its group in a circle, then its name; the shown one is a solid row. */
function scenarioRow(member: Scenario, number: number, current: Scenario, session: PrototypeSession): m.Vnode {
  const isCurrent = member === current;
  return m(
    "button",
    {
      class: `flex w-full items-center gap-3 rounded-lg px-2 py-1.5 text-left text-[15px] leading-5 ${
        isCurrent ? "bg-primary text-inverse-primary" : "text-primary hover:bg-fill-hover"
      }`,
      "aria-current": isCurrent ? "true" : undefined,
      // The list opens scrolled to the state shown.
      oncreate: isCurrent ? (vnode: m.VnodeDOM) => vnode.dom.scrollIntoView({ block: "nearest" }) : undefined,
      onclick: () => reloadWith({ ...session, scenarioId: member.id }),
    },
    [
      m(
        "span",
        {
          class: `inline-flex size-6 shrink-0 items-center justify-center rounded-full text-xs ${
            isCurrent
              ? "bg-[color-mix(in_srgb,var(--c-text-inverse-primary)_20%,transparent)]"
              : "border border-default text-secondary"
          }`,
        },
        String(number),
      ),
      m("span", { class: "min-w-0" }, member.label),
    ],
  );
}

/** The states to choose from under their group names, numbered within each group. A search's results also name
 * their category. */
function scenarioList(
  scenarios: Scenario[],
  current: Scenario,
  session: PrototypeSession,
  isSearchResult: boolean,
): m.Vnode {
  if (scenarios.length === 0) return m("p", { class: "px-2 text-[13px] text-tertiary" }, "No state matches.");
  return m(
    "div",
    { class: "-mx-2 flex max-h-72 flex-col gap-3 overflow-auto px-2" },
    [...byGroup(scenarios)].map(([group, members]) =>
      m("div", { class: "flex flex-col gap-0.5" }, [
        m("span", { class: "px-2 pb-1" }, sectionLabel(isSearchResult ? `${categoryOf(members[0]).label} · ${group}` : group)),
        ...members.map((member, index) => scenarioRow(member, index + 1, current, session)),
      ]),
    ),
  );
}

/** One dropdown for each control over the scenario, then a way to clear them and a link to what is shown. */
function controlsSection(session: PrototypeSession, select: string, button: string): m.Vnode {
  const isAnyChosen = GLOBAL_CONTROLS.some(
    (control) => (session.controls[control.id] ?? AS_THE_STATE_HAS_IT) !== AS_THE_STATE_HAS_IT,
  );
  // Folded away until wanted, so the panel stays the size of the list; open while any control is set.
  return m("details", { class: "group flex flex-col", open: isAnyChosen }, [
    m(
      "summary",
      { class: "flex cursor-pointer list-none items-center gap-1 [&::-webkit-details-marker]:hidden" },
      [
        sectionLabel(isAnyChosen ? "controls (set)" : "controls"),
        m("span", { class: "text-[11px] text-tertiary transition-transform group-open:rotate-90" }, "▸"),
      ],
    ),
    m("div", { class: "mt-2 flex flex-col gap-2" }, [
    ...GLOBAL_CONTROLS.map((control) => {
      const chosen = session.controls[control.id] ?? AS_THE_STATE_HAS_IT;
      return m("label", { class: "grid grid-cols-[6.5rem_1fr] items-center gap-2" }, [
        m("span", { class: `text-[13px] ${chosen === AS_THE_STATE_HAS_IT ? "text-secondary" : "text-primary"}` }, control.label),
        m(
          "select",
          {
            class: select,
            value: chosen,
            onchange: (event: Event) =>
              reloadWith({
                ...session,
                controls: { ...session.controls, [control.id]: (event.target as HTMLSelectElement).value },
              }),
          },
          Object.entries(control.options).map(([value, option]) => m("option", { value }, option.label)),
        ),
      ]);
    }),
    m("div", { class: "flex gap-2" }, [
      m(
        "button",
        {
          class: `${button} flex-1 disabled:opacity-40`,
          disabled: !isAnyChosen,
          onclick: () => reloadWith({ ...session, controls: {} }),
        },
        "Reset controls",
      ),
      m(
        "button",
        {
          class: `${button} flex-1`,
          title: "Copy a link to this scenario with these controls",
          onclick: () => void navigator.clipboard.writeText(linkTo(session)),
        },
        "Copy link",
      ),
    ]),
    ]),
  ]);
}

export function ScenarioPicker(initial: m.Vnode<PickerAttrs>): m.Component<PickerAttrs> {
  const session = initial.attrs.boot.session;
  const keyListener = (event: KeyboardEvent): void => onKeyDown(session, event);
  let shownCategory = categoryOf(initial.attrs.boot.scenario);
  let query = "";
  return {
    oncreate: () => document.addEventListener("keydown", keyListener),
    onremove: () => document.removeEventListener("keydown", keyListener),
    view: ({ attrs }) => {
      const { scenario, backend } = attrs.boot;
      const currentCategory = categoryOf(scenario);
      const inCategory = scenariosIn(currentCategory);
      const isSearching = query.trim() !== "";
      // A white card in either of the app's themes, like the other prototypes' panels.
      const select =
        "w-full h-9 rounded-xl border border-default bg-white px-3 text-[14px] text-primary";
      const button =
        "h-9 rounded-xl border border-default bg-white px-3 text-[14px] text-primary hover:bg-fill-hover";
      if (session.isPickerCollapsed) {
        return m(
          "button",
          {
            class:
              "light fixed right-3 bottom-3 z-[2147483647] rounded-full bg-white px-4 py-2 text-[14px] text-primary shadow-overlay ring-1 ring-[var(--c-border-default)]",
            onclick: () => {
              writeSession({ ...session, isPickerCollapsed: false });
              session.isPickerCollapsed = false;
            },
          },
          `Prototype: ${scenario.group} / ${scenario.label}`,
        );
      }
      return m(
        "aside",
        {
          class:
            "light fixed right-3 bottom-3 z-[2147483647] flex max-h-[calc(100vh-1.5rem)] w-[23rem] flex-col gap-4 overflow-auto rounded-2xl bg-white p-4 text-primary shadow-overlay ring-1 ring-[var(--c-border-default)]",
          "aria-label": "Prototype state picker",
        },
        [
          m("div", { class: "flex flex-col gap-2" }, [
            m("div", { class: "flex items-center justify-between" }, [
              sectionLabel(
                `state ${inCategory.indexOf(scenario) + 1} of ${inCategory.length} in ${currentCategory.label} (${SCENARIOS.length} in all)`,
              ),
              m(
                "button",
                {
                  class: "text-[13px] text-tertiary hover:text-primary",
                  onclick: () => {
                    writeSession({ ...session, isPickerCollapsed: true });
                    session.isPickerCollapsed = true;
                  },
                },
                "hide",
              ),
            ]),
            categorySelect(shownCategory, select, (category) => {
              shownCategory = category;
              query = "";
            }),
            m("input", {
              class: select,
              type: "search",
              placeholder: "Search every state",
              value: query,
              oninput: (event: Event) => {
                query = (event.target as HTMLInputElement).value;
              },
            }),
          ]),
          scenarioList(isSearching ? matching(query) : scenariosIn(shownCategory), scenario, session, isSearching),
          scenario.note === undefined ? null : m("p", { class: "text-[13px] leading-5 text-secondary" }, scenario.note),
          m("div", { class: "flex gap-2" }, [
            m("button", { class: `${button} flex-1`, onclick: () => step(session, -1), title: "Alt+Left (Alt+Up: previous category)" }, "Previous"),
            m("button", { class: `${button} flex-1`, onclick: () => step(session, 1), title: "Alt+Right (Alt+Down: next category)" }, "Next"),
          ]),
          m("div", { class: "flex flex-col gap-2" }, [
            sectionLabel("view"),
            m("div", { class: "flex gap-2" }, [
              m(
                "select",
                {
                  class: select,
                  "aria-label": "Theme",
                  value: session.theme,
                  onchange: (event: Event) =>
                    reloadWith({ ...session, theme: (event.target as HTMLSelectElement).value as PrototypeTheme }),
                },
                [m("option", { value: "light" }, "Light"), m("option", { value: "dark" }, "Dark")],
              ),
              m(
                "select",
                {
                  class: select,
                  "aria-label": "Window chrome",
                  value: session.chrome,
                  onchange: (event: Event) =>
                    reloadWith({ ...session, chrome: (event.target as HTMLSelectElement).value as PrototypeChrome }),
                },
                (Object.keys(CHROME_LABELS) as PrototypeChrome[]).map((chrome) =>
                  m("option", { value: chrome }, CHROME_LABELS[chrome]),
                ),
              ),
            ]),
          ]),
          controlsSection(session, select, button),
          backend.unanswered.length === 0
            ? null
            : m("details", { class: "text-[13px] text-secondary" }, [
                m("summary", `${backend.unanswered.length} request(s) this scenario does not answer`),
                m(
                  "ul",
                  { class: "mt-1 max-h-32 overflow-auto font-mono" },
                  backend.unanswered.map((request) => m("li", `${request.method} ${request.path}`)),
                ),
              ]),
        ],
      );
    },
  };
}
