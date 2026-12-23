// The controls that apply to every scenario: each changes one thing about the
// app's surroundings (the network, the accounts signed in, the notifications,
// the app's own update) on top of whatever the scenario shows, so any screen
// can be seen in any combination of them. Each control's first option leaves
// the scenario as it is.

import { ACCOUNT, SEVERAL_NOTIFICATIONS, UPDATE_DOWNLOADED, withAccounts, withNotifications, withPendingRequests } from "./fixtures";
import { UP_TO_DATE } from "./fakeNative";
import type { RouteTable } from "./fakeBackend";
import type { Scenario, ScenarioPatch } from "./scenario";
import type { UiSnapshot } from "../../generated/ui";

export interface ControlOption {
  label: string;
  patch: ScenarioPatch;
}

export interface Control {
  id: string;
  label: string;
  /** The first is the default, which changes nothing. */
  options: Record<string, ControlOption>;
}

export const AS_THE_STATE_HAS_IT = "scenario";

const UNCHANGED: ControlOption = { label: "As the state has it", patch: {} };

function withNetwork(snapshot: UiSnapshot, environment: UiSnapshot["environment"]["state"], discovery: UiSnapshot["discovery_health"]["state"]): UiSnapshot {
  return {
    ...snapshot,
    environment: { type: "environment", state: environment },
    discovery_health: { type: "discovery_health", state: discovery },
  };
}

export const GLOBAL_CONTROLS: Control[] = [
  {
    id: "network",
    label: "Network",
    options: {
      [AS_THE_STATE_HAS_IT]: UNCHANGED,
      online: { label: "Online", patch: { snapshot: (s) => withNetwork(s, "NONE", "healthy"), isReconnecting: false } },
      offline: { label: "This computer is offline", patch: { snapshot: (s) => withNetwork(s, "OFFLINE", "healthy") } },
      "ssh-blocked": { label: "The network blocks SSH", patch: { snapshot: (s) => withNetwork(s, "SSH_BLOCKED", "healthy") } },
      "discovery-reconnecting": {
        label: "Lost the workspaces, reconnecting",
        patch: { snapshot: (s) => withNetwork(s, "NONE", "reconnecting") },
      },
      "discovery-blocked": {
        label: "Lost the workspaces, can't reconnect",
        patch: { snapshot: (s) => withNetwork(s, "NONE", "blocked") },
      },
      "app-reconnecting": { label: "Reconnecting to the app", patch: { isReconnecting: true } },
    },
  },
  {
    id: "accounts",
    label: "Accounts",
    options: {
      [AS_THE_STATE_HAS_IT]: UNCHANGED,
      one: {
        label: "One account",
        patch: {
          snapshot: (s) => ({ ...s, accounts: { ...s.accounts, accounts: [ACCOUNT], signed_out_accounts: [] } }),
        },
      },
      two: { label: "Two accounts", patch: { snapshot: (s) => withAccounts(s, false) } },
      "two-and-signed-out": { label: "Two, and one signed out", patch: { snapshot: (s) => withAccounts(s, true) } },
    },
  },
  {
    id: "notifications",
    label: "Notifications",
    options: {
      [AS_THE_STATE_HAS_IT]: UNCHANGED,
      none: {
        label: "None",
        patch: { snapshot: (s) => withPendingRequests(withNotifications(s, []), []) },
      },
      unread: { label: "Several unread", patch: { snapshot: (s) => withNotifications(s, SEVERAL_NOTIFICATIONS) } },
      "unread-and-requests": {
        label: "Unread, and requests waiting",
        patch: {
          // The details of a waiting request are read when it is opened, as the badges' scenarios leave them.
          answers: { "GET /ui/api/workspaces/*/machine/requests/*": "pending" },
          snapshot: (s) =>
            withPendingRequests(
              withNotifications(s, SEVERAL_NOTIFICATIONS),
              SEVERAL_NOTIFICATIONS.filter((entry) => !entry.is_resolved && entry.request_id !== "").map(
                (entry) => entry.workspace_agent_id,
              ),
            ),
        },
      },
    },
  },
  {
    id: "update",
    label: "App update",
    options: {
      [AS_THE_STATE_HAS_IT]: UNCHANGED,
      "up-to-date": { label: "Up to date", patch: { updateState: UP_TO_DATE } },
      downloaded: { label: "Downloaded, restart to install", patch: { updateState: UPDATE_DOWNLOADED } },
    },
  },
];

/** The patches the chosen options make, in the order the controls are listed. */
export function chosenPatches(choices: Record<string, string>): ScenarioPatch[] {
  return GLOBAL_CONTROLS.map((control) => control.options[choices[control.id] ?? AS_THE_STATE_HAS_IT]?.patch ?? {});
}

/** `scenario` with the chosen options' changes on top: each option's answers and settings win over the scenario's. */
export function withChosenOptions(scenario: Scenario, choices: Record<string, string>): Scenario {
  return chosenPatches(choices).reduce<Scenario>((shown, patch) => {
    const shownSnapshot = shown.snapshot;
    const patchSnapshot = patch.snapshot;
    const shownAfterStart = shown.afterStart;
    const patchAfterStart = patch.afterStart;
    return {
      ...shown,
      snapshot:
        patchSnapshot === undefined
          ? shownSnapshot
          : (base) => patchSnapshot(shownSnapshot === undefined ? base : shownSnapshot(base)),
      // The fake backend takes the first route that fits, so the option's come first.
      answers: patch.answers === undefined ? shown.answers : { ...patch.answers, ...withoutKeysOf(shown.answers, patch.answers) },
      updateState: patch.updateState ?? shown.updateState,
      isReconnecting: patch.isReconnecting ?? shown.isReconnecting,
      afterStart:
        patchAfterStart === undefined
          ? shownAfterStart
          : async (context) => {
              await shownAfterStart?.(context);
              await patchAfterStart(context);
            },
    };
  }, scenario);
}

function withoutKeysOf(table: RouteTable | undefined, taken: RouteTable): RouteTable {
  return Object.fromEntries(Object.entries(table ?? {}).filter(([key]) => !(key in taken)));
}
