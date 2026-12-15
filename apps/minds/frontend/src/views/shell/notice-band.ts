// What the shell's failure notice says, as a pure decision.
//
// One producer for the two surfaces the app has: the band that layers over a
// displayed machine, and the in-page notice a hub page renders instead (a
// band over a hub page would reserve height with nothing behind it to
// preserve). Both read this module, so their copy cannot drift apart.
//
// Relevance, not severity, picks the condition. A dead discovery consumer IS
// the loss of every machine, so it names itself rather than the stuck machine
// it produces -- restarting that machine would not help.
//
// A workspace's update is not the band's: it is said by the titlebar's status
// pill, which takes no height from the workspace.

import type { PlatformNotice } from "../../platform/notices";
import type {
  DiscoveryHealth,
  EnvironmentCondition,
  RecoveryFailureCause,
  RecoveryKind,
  WorkspaceHealth,
} from "../../models/health";
import {
  MAINTENANCE_MESSAGE,
  RETIRED_MESSAGE,
  SUSPENDED_MESSAGE,
  isMaintenanceHold,
  isRetiredHold,
  isSuspensionHold,
} from "../pages/landing-controls";

/** What an action asks the shell to do. The views bind these; the decision
 * itself stays free of routing and IPC. */
export type NoticeActionKind = "open-recovery" | "restart-app" | "platform";

export interface NoticeAction {
  label: string;
  kind: NoticeActionKind;
}

export interface NoticePayload {
  /** Identity for replacement. States that share a key never rewrite the
   * strip as the tracker steps between them. */
  key:
    | "discovery-blocked"
    | "environment-blocked"
    | "workspace-recovering"
    | "workspace-restart-failed"
    | "workspace-maintenance"
    | "workspace-retired"
    | "workspace-suspended"
    | "platform";
  variant: "info" | "warn" | "error";
  message: string;
  /** The buttons beside the message, the first the main one; empty for none. */
  actions: NoticeAction[];
}

const DISCOVERY_BLOCKED_MESSAGE =
  "Imbue Studio lost contact with your workspaces and can't reconnect on its own. Your work is safe.";
/** In a browser there is no button to restart the app with, so the line says
 * where the app to restart is running. */
const DISCOVERY_BLOCKED_BROWSER_REMEDY = "Restart the Imbue Studio app on the computer running it.";

/** The conditions with a line to say: a measured, confirmed block. */
type EnvironmentBlock = Exclude<EnvironmentCondition, "NONE" | "UNKNOWN">;

function isEnvironmentBlock(condition: EnvironmentCondition): condition is EnvironmentBlock {
  return condition !== "NONE" && condition !== "UNKNOWN";
}

/**
 * What this device's own condition means, in one line.
 *
 * The two states are never collapsed into one "connection problem". On a
 * network that blocks SSH the user's browser works, so telling them they are
 * offline is a claim they can see is false -- and they would reasonably
 * discount whatever the app says next.
 *
 * Each line reports only this device, because this device is all that was
 * measured. Reassuring the user that their machines are still running would be
 * a claim about the far side of a connection nothing here can make:
 * Imbue Studio stopped being able to look at exactly the moment it went
 * offline, so a machine that died a second earlier would be described as fine.
 */
const ENVIRONMENT_BLOCKED_MESSAGE: Record<EnvironmentBlock, string> = {
  OFFLINE: "No network connection.",
  SSH_BLOCKED: "This network won't let Imbue Studio reach your workspaces. Try a different network.",
};

/** Restarting the app is a desktop affordance. In a browser there is no app to
 * restart from here, so the notice offers no button -- a button that cannot act
 * is worse than none -- and says where the app is running instead. */
function discoveryBlockedNotice(isRestartAppAvailable: boolean): NoticePayload {
  return {
    key: "discovery-blocked",
    variant: "error",
    message: isRestartAppAvailable
      ? DISCOVERY_BLOCKED_MESSAGE
      : `${DISCOVERY_BLOCKED_MESSAGE} ${DISCOVERY_BLOCKED_BROWSER_REMEDY}`,
    actions: isRestartAppAvailable ? [{ label: "Restart Imbue Studio", kind: "restart-app" }] : [],
  };
}

/**
 * Everything beyond the machine's own health that can change what the band says.
 */
export interface NoticeBandContext {
  /** False in a browser, where there is no app to offer a restart of. */
  isRestartAppAvailable?: boolean;
  /** The provider hosting this machine, when discovery cannot reach it. */
  unreachableProviderLabel?: string | null;
  /** Discovery cannot reach this machine's provider, named or not. */
  isBackendUnreachable?: boolean;
  /** True of this device as a whole, before any machine has been convicted.
   * "UNKNOWN" while nothing has been measured, which withholds every blame
   * below it rather than clearing the device. */
  deviceEnvironment?: EnvironmentCondition;
  /** Which recovery is in flight, from the health frame: "restart" is the
   * user's own stop+start bounce, "start" the app's unattended dispatch, null
   * no recovery to describe. */
  recoveryKind?: RecoveryKind | null;
  /** False for a machine on this device, which the network cannot explain. */
  isWorkspaceNetworkDependent?: boolean;
  /** This one connection failed on this device, on a network that works. */
  isDeviceCannotConnect?: boolean;
  /** Why the last recovery failed, from the health frame; null when none has. */
  recoveryFailureCause?: RecoveryFailureCause | null;
  /** The machine's lifecycle liveness (RUNNING / STOPPED / STOPPING / STARTING /
   * UNKNOWN), "" when the machine's host cannot be stopped from Imbue Studio. */
  liveness?: string;
  /** Why the machine's current stop happened (owner / maintenance / idle /
   * suspension / unknown), "" while running or when not known. */
  stopKind?: string;
  /** An update is landing in this machine: the apply took its services down
   * on purpose, and the apply modal over it says so. */
  isUpdateApplying?: boolean;
}

/**
 * The band over a displayed machine, or null for no band.
 *
 * Discovery death outranks the machine's own health because it explains it:
 * while the consumer is dead every machine reads stuck, and only one of the
 * two conditions has an action that helps. The explanations below it are the
 * same shape at narrowing scales, and are ranked by how much they explain.
 * This device having no usable network is the widest: it takes down the
 * provider poll as well, so naming the provider under it would blame a backend
 * that is fine. An unreachable backend is next -- this machine reads stuck
 * because Imbue Studio cannot reach the provider that hosts it, so the band names the
 * provider rather than the machine. A connection that failed on this device,
 * on a network that otherwise works, is the narrowest: this one machine reads
 * stuck because the app could not build a connection to it, not because
 * anything is wrong with it. All three keep the recovering notice's key -- the
 * condition is still "we have lost contact and are still trying", only better
 * explained -- so the strip is not rewritten as an explanation lands and
 * clears. Discovery death does not: it is not this machine's condition at all,
 * and its notice carries its own key and its own action.
 *
 * An update's apply step silences the machine's own health (it explains it,
 * and the apply modal over the machine says so) but not this device's own
 * condition (which it does not explain).
 *
 * A machine in a connector-owned lifecycle state (stopping, stopped, starting)
 * is expectedly unreachable, so its health reading is masked to healthy before
 * any of the above is consulted. When that stop is an operator's maintenance
 * hold, the band says so instead -- ranked right after discovery death, above
 * this device's own condition: the machine is down because someone asked for
 * that, whatever this device's network is doing.
 */
export function noticeBandFor(
  reportedWorkspaceHealth: WorkspaceHealth,
  discoveryHealth: DiscoveryHealth,
  isWorkspaceDisplayed: boolean,
  context: NoticeBandContext = {},
): NoticePayload | null {
  const {
    isRestartAppAvailable = true,
    unreachableProviderLabel = null,
    isBackendUnreachable = unreachableProviderLabel !== null,
    deviceEnvironment = "NONE",
    recoveryKind = null,
    isWorkspaceNetworkDependent = true,
    isDeviceCannotConnect = false,
    recoveryFailureCause = null,
    liveness = "",
    stopKind = "",
    isUpdateApplying = false,
  } = context;
  if (!isWorkspaceDisplayed) return null;
  if (discoveryHealth === "blocked") return discoveryBlockedNotice(isRestartAppAvailable);
  // The machines list withholds a health badge on the same rule.
  const isStoppedOnPurpose = liveness === "STOPPED" || liveness === "STOPPING" || liveness === "STARTING";
  if (isMaintenanceHold(liveness, stopKind)) {
    return { key: "workspace-maintenance", variant: "info", message: MAINTENANCE_MESSAGE, actions: [] };
  }
  if (isRetiredHold(liveness, stopKind)) {
    return { key: "workspace-retired", variant: "info", message: RETIRED_MESSAGE, actions: [] };
  }
  if (isSuspensionHold(liveness, stopKind)) {
    return { key: "workspace-suspended", variant: "info", message: SUSPENDED_MESSAGE, actions: [] };
  }
  const workspaceHealth: WorkspaceHealth = isStoppedOnPurpose ? "healthy" : reportedWorkspaceHealth;
  // This device's own condition outranks the backend's for the same reason
  // discovery death outranks both: it explains them. A laptop with no network
  // cannot reach the provider either, so its poll errors too -- naming the
  // provider there would blame a backend that is fine for a condition the user
  // can fix. It keeps the recovering key, since the condition is still "we have
  // lost contact", only correctly attributed. It speaks over a healthy machine
  // too, offering nothing: there is no recovery card to open. The one exception
  // is a restart the user asked for -- their own stop+start bounce narrates
  // itself, since there is a recovery to report and the waiting state would be
  // false. The app's own unattended start is not that: it is entered unasked,
  // within seconds of any network flap, and lasts as long as the network is
  // down, which is precisely when the device's condition is the explanation
  // the user needs.
  //
  // And it is silent over a machine that runs on this device: a docker
  // container answers over loopback with the wifi off, so a dead network
  // explains nothing about its outage. Displacing its recovery notice would
  // blame the network for a machine the network cannot touch, and send the
  // user to a card for a recovery that would have worked.
  // Read from the reported health: the bounce runs through the connector's
  // own states, whose masking above would otherwise hide it here.
  const isUserBounceRunning = reportedWorkspaceHealth === "recovering" && recoveryKind === "restart";
  const condition: EnvironmentCondition =
    isUserBounceRunning || !isWorkspaceNetworkDependent ? "NONE" : deviceEnvironment;
  // The apply silences the machine's own health because it explains it: the
  // app took those services down on purpose (the recovery card is withheld for
  // the same reason). It explains nothing about this device, so a CONFIRMED
  // device block still speaks; an unmeasured device names nobody, so the apply
  // still silences it. A machine that dies mid-prepare is an ordinary outage.
  if (isUpdateApplying && !isEnvironmentBlock(condition)) return null;
  // The three explanations in rank order, each one line. They differ only in
  // what they say, so the ranking is the whole of the logic and is kept where
  // it can be read as a list -- the payload they share is built once below.
  //
  // The provider's name is the cause alone: one line over the machine's own
  // screen has room for the condition, not for what it means for this machine
  // or what Imbue Studio is doing about it. The device-side line likewise says whose
  // fault it is and nothing else -- its remedy is an app restart, a real
  // interruption, offered from the card next to the error that justifies it.
  //
  // An unmeasured device names nobody. Both lines below it blame something on
  // the far side of this device's network, and until a probe has looked at
  // that network there is no ground to say the provider is what failed --
  // after a wake, the provider's own poll errored because the laptop was
  // asleep, and naming it would be the wrong headline. The generic recovering
  // line below still speaks, so the user is not left with nothing.
  const explanation = isEnvironmentBlock(condition)
    ? ENVIRONMENT_BLOCKED_MESSAGE[condition]
    : workspaceHealth === "healthy" || condition === "UNKNOWN"
      ? null
      : unreachableProviderLabel !== null
        ? `Can't connect to ${unreachableProviderLabel}`
        : isBackendUnreachable
          ? "Can't reach this workspace right now"
          : isDeviceCannotConnect
            ? DEVICE_CANNOT_CONNECT_MESSAGE
            : null;
  if (explanation !== null) {
    return {
      key: "workspace-recovering",
      variant: "warn",
      message: explanation,
      // The device's own condition is the one explanation that also speaks over
      // a healthy machine, and there is no recovery card to open for one.
      actions: workspaceHealth !== "healthy" ? [OPEN_RECOVERY] : [],
    };
  }
  if (workspaceHealth === "recovery_failed") {
    return {
      key: "workspace-restart-failed",
      variant: "error",
      // Just the condition. What to do about it, and what it costs, belongs
      // to the card behind "Open recovery" -- the band is one line over the
      // machine's own screen, not the place to argue a remedy. A host key this
      // device does not trust is this device's condition, as the card says.
      message:
        recoveryFailureCause === "HOST_KEY_MISMATCH"
          ? DEVICE_CANNOT_CONNECT_MESSAGE
          : "This workspace stopped responding.",
      actions: [OPEN_RECOVERY],
    };
  }
  if (workspaceHealth === "stuck" || workspaceHealth === "recovering") {
    return {
      key: "workspace-recovering",
      variant: "warn",
      // One line for both states: recovery steps between them on its own, and
      // a second near-identical sentence tells the user nothing the first did
      // not -- it only rewrites the strip mid-read.
      message: "Lost connection to this workspace. Reconnecting…",
      actions: [OPEN_RECOVERY],
    };
  }
  return null;
}

const OPEN_RECOVERY: NoticeAction = { label: "Open recovery", kind: "open-recovery" };

const DEVICE_CANNOT_CONNECT_MESSAGE = "Can't connect to this workspace from this device";

/**
 * The notice a hub page renders in its own flow, or null for none.
 *
 * Only app-wide conditions qualify: a single machine's health is not a hub
 * page's concern, and the machines list already badges that per row. Discovery
 * death is one such condition, and so is this device having no usable network
 * -- it is one fact about the laptop however many machines it takes down, and a
 * user looking at a hub page has no band to read it from. It carries no action,
 * because there is nothing in the app that fixes it.
 */
export function localPageNoticeFor(
  discoveryHealth: DiscoveryHealth,
  isRestartAppAvailable = true,
  environment: EnvironmentCondition = "NONE",
): NoticePayload | null {
  if (discoveryHealth === "blocked") return discoveryBlockedNotice(isRestartAppAvailable);
  if (!isEnvironmentBlock(environment)) return null;
  return {
    key: "environment-blocked",
    variant: "warn",
    message: ENVIRONMENT_BLOCKED_MESSAGE[environment],
    actions: [],
  };
}

/** What the platform itself has to say, as the strip and the hub pages show
 * a condition: the first of its notices, which is the most pressing. Its
 * action is the notice's own, which the views run. */
export function platformNoticeFor(notices: readonly PlatformNotice[]): NoticePayload | null {
  const notice = notices[0];
  if (notice === undefined) return null;
  return {
    key: "platform",
    variant: notice.variant,
    message: notice.message,
    actions: notice.action === null ? [] : [{ label: notice.action.label, kind: "platform" }],
  };
}
