// The adapter of the running app in the prototype build, where the build's
// configuration (vite.prototype.config.ts) resolves `current.ts` to this
// module. It is the desktop's own adapter over a fake backend and a frozen
// feed, so every page renders as the desktop app draws it, in whichever
// state the chosen scenario puts it.

import m from "mithril";
import type { UiBootstrap } from "../generated/ui";
import type { PlatformAdapter } from "./adapter";
import { createDesktopAdapter } from "./desktop/adapter";
import { desktopTransportOverFetch } from "./desktop/transport";
import { defaultAnswers } from "./prototype/defaultAnswers";
import { FakeBackend } from "./prototype/fakeBackend";
import { withChosenOptions } from "./prototype/controls";
import { NOT_AFTER_AN_UPDATE, UP_TO_DATE, fakeNativeSurface } from "./prototype/fakeNative";
import { BASE_SEED, baseSnapshot } from "./prototype/fixtures";
import type { Scenario } from "./prototype/scenario";
import { scenarioById } from "./prototype/scenarios";
import type { PrototypeSession } from "./prototype/session";
import { readSession } from "./prototype/session";
import { StaticFeed } from "./prototype/staticFeed";

export interface PrototypeBoot {
  session: PrototypeSession;
  /** The scenario chosen, as listed. */
  scenario: Scenario;
  /** The scenario as shown: the chosen scenario with the controls' options on top. */
  shown: Scenario;
  backend: FakeBackend;
}

let current: PlatformAdapter | null = null;
let boot: PrototypeBoot | null = null;

/** Set the page up as the chosen scenario's: called once, before the app's
 * entry runs, since the app reads the bootstrap and the desktop shell's
 * surface as it starts. */
export function bootPrototype(): PrototypeBoot {
  const session = readSession();
  const scenario = scenarioById(session.scenarioId);
  const shown = withChosenOptions(scenario, session.controls);
  const snapshot = (shown.snapshot ?? ((base) => base))(baseSnapshot());
  const bootstrap: UiBootstrap = {
    profiling: { is_enabled: false },
    schema_version: 0,
    seed: { ...BASE_SEED, is_mac: session.chrome === "mac", ...shown.seed },
    snapshot,
  };
  window.__MINDS_BOOTSTRAP__ = bootstrap;
  if (session.chrome !== "browser") {
    window.mindsNative = fakeNativeSurface(
      session.chrome,
      shown.updateState ?? UP_TO_DATE,
      shown.launchVersionChange ?? NOT_AFTER_AN_UPDATE,
    );
  }
  document.documentElement.classList.toggle("dark", session.theme === "dark");
  // The page opens on the scenario's route, the address a link to it names.
  history.replaceState(null, "", shown.route);
  const backend = new FakeBackend([shown.answers ?? {}, defaultAnswers()], shown.streams ?? {}, () => m.redraw());
  const transport = desktopTransportOverFetch(backend.fetch, backend.openEventSource);
  const desktop = createDesktopAdapter(transport, () => window.location.origin);
  const feed = new StaticFeed(snapshot, shown.isReconnecting === true);
  current = { ...desktop, feed };
  boot = { session, scenario, shown, backend };
  return boot;
}

export function prototypeBoot(): PrototypeBoot {
  if (boot === null) throw new Error("The prototype was not booted before the app asked for it.");
  return boot;
}

export function getPlatform(): PlatformAdapter {
  if (current === null) throw new Error("The prototype was not booted before the app asked for its platform.");
  return current;
}
