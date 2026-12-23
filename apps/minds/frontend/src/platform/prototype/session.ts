// What the person reviewing the prototype chose: the scenario on screen, the
// option of each control over it, the theme, and which desktop's window
// chrome the bar wears. Kept in the tab's session storage, since every choice
// reloads the page to boot it afresh.

import { AS_THE_STATE_HAS_IT, GLOBAL_CONTROLS } from "./controls";

export type PrototypeChrome = "mac" | "windows" | "linux-native-frame" | "browser";
export type PrototypeTheme = "light" | "dark";

export interface PrototypeSession {
  scenarioId: string;
  /** Each control's chosen option, by the control's id; a control left out is as the scenario has it. */
  controls: Record<string, string>;
  theme: PrototypeTheme;
  chrome: PrototypeChrome;
  isPickerCollapsed: boolean;
}

const STORAGE_KEY = "minds-prototype-session";

export const DEFAULT_SESSION: PrototypeSession = {
  scenarioId: "home-several",
  controls: {},
  theme: "light",
  chrome: "mac",
  isPickerCollapsed: false,
};

export function readSession(): PrototypeSession {
  const stored = sessionStorage.getItem(STORAGE_KEY);
  const session = stored === null ? DEFAULT_SESSION : { ...DEFAULT_SESSION, ...(JSON.parse(stored) as Partial<PrototypeSession>) };
  // An address names a scenario (`?scenario=`) and any control's option (`?network=offline`), so a state can be
  // linked to. What it names is kept, so a reload (Vite's, after an edit) stays on it once the scenario's route has
  // replaced the address.
  const params = new URLSearchParams(window.location.search);
  const linkedScenario = params.get("scenario");
  const linkedControls = Object.fromEntries(
    GLOBAL_CONTROLS.flatMap((control) => {
      const option = params.get(control.id);
      return option !== null && option in control.options ? [[control.id, option]] : [];
    }),
  );
  if (linkedScenario === null && Object.keys(linkedControls).length === 0) return session;
  const linked = {
    ...session,
    scenarioId: linkedScenario ?? session.scenarioId,
    controls: { ...session.controls, ...linkedControls },
  };
  writeSession(linked);
  return linked;
}

/** The address that opens `session`'s scenario with its controls' options. */
export function linkTo(session: PrototypeSession): string {
  const params = new URLSearchParams({ scenario: session.scenarioId });
  for (const control of GLOBAL_CONTROLS) {
    const option = session.controls[control.id];
    if (option !== undefined && option !== AS_THE_STATE_HAS_IT) params.set(control.id, option);
  }
  return `${window.location.origin}/?${params.toString()}`;
}

export function writeSession(session: PrototypeSession): void {
  sessionStorage.setItem(STORAGE_KEY, JSON.stringify(session));
}
