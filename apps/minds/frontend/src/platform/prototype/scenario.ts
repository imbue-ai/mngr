// One state of the app the prototype can show: the bootstrap it boots from,
// the backend's answers while it runs, the route it opens on, and what the
// desktop shell around it says.

import type { AppContext } from "../../app-context";
import type { UiBootstrapSeed, UiSnapshot } from "../../generated/ui";
import type { LaunchVersionChange, UpdateState } from "../../electron-bridge";
import type { RouteTable, StreamTable } from "./fakeBackend";

export interface Scenario {
  id: string;
  /** The surface the scenario shows, which the picker groups by. */
  group: string;
  label: string;
  /** What to look at, for a state whose difference is not obvious at a glance. */
  note?: string;
  route: string;
  snapshot?: (base: UiSnapshot) => UiSnapshot;
  seed?: Partial<UiBootstrapSeed>;
  /** Answers given ahead of the defaults. */
  answers?: RouteTable;
  /** The events each stream the scenario's pages open pushes (an operation's log). */
  streams?: StreamTable;
  updateState?: UpdateState;
  /** What main says of this launch: the auto-update prompt asks after an app update. */
  launchVersionChange?: LaunchVersionChange;
  isReconnecting?: boolean;
  /** Put the app the rest of the way into the state once it has started: open
   * a menu, a dialog, or a panel no bootstrap or address opens. */
  afterStart?: (context: AppContext) => void | Promise<void>;
}

/** One surface's states, and the answers its pages read in all of them. */
export interface Surface {
  scenarios: Scenario[];
  answers: RouteTable;
}

/** What one option of a control changes in whichever scenario is shown. */
export type ScenarioPatch = Pick<Scenario, "snapshot" | "answers" | "updateState" | "isReconnecting" | "afterStart">;
