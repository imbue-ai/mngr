// What the web's lifecycle client is built from, and the waits its
// operations share: on a machine reaching a status at the connector, and on a
// workspace answering this browser as its owner.

import {
  browserSchedule,
  MAX_CONSECUTIVE_POLL_FAILURES,
} from "../../lifecycle/operation";
import type { Operation, Schedule } from "../../lifecycle/operation";
import type { DestroyEnd, DestroyStep } from "../../lifecycle/workspaces";
import type { Machine } from "../../connector/machines";
import type { RequestOutcome } from "../../result";
import { MANAGED_FROM_DESKTOP_CODE } from "../../workspace/refusals";
import type { ReleaseChannelName } from "../../workspace/releaseChannel";
import type { WorkspaceRoutes } from "../../workspace/routes";
import type { CheckedSealingKey, SealingKey } from "../account/dataKey";
import type { WebSession } from "../account/session";
import {
  generateKeypair,
  opensshPrivateKeyPem,
  opensshPublicKeyLine,
} from "../account/sshKey";
import {
  isImbueCloudRecord,
  ownCloudLabelOf,
} from "../account/workspaceRecords";
import type { WebSettingsDocument } from "../account/settingsDocument";
import type {
  WebWorkspaceRecords,
  WorkspaceRecord,
} from "../account/workspaceRecords";
import { SHARE_ADDRESS_KEPT_MS } from "../workspace/reach";
import type { OwnerReach, WorkspaceReach } from "../workspace/reach";
import { recordRefusal, refused } from "./failures";
import type { FailedResult } from "./failures";
import type { MachineRoutes } from "./machines";
import { waitOn } from "./runningOperation";

/** What an operation did to a workspace, for whoever keeps the page's state
 * current. */
export type LifecycleChange =
  /** A create's claim answered: the workspace has its machine and its record. */
  | "claimed"
  | "created"
  | "started"
  /** A stop the owner asked for has ended. */
  | "stopped"
  /** The machine has stopped on the way to the start a restart ends with. */
  | "stopped-to-restart"
  | "destroyed"
  | "resized"
  | "renamed"
  | "recoloured";

/** A workspace's SSH key as the tab generates one. */
export interface GeneratedSshKey {
  /** The line that authorizes the key on a machine. */
  readonly publicKeyLine: string;
  /** The private key, as OpenSSH writes one. */
  readonly privateKeyPem: string;
}

/** The comment a key the web generated carries, which says where it came from. */
const WEB_KEY_COMMENT = "minds-web";

/** Generate a workspace's SSH key in the tab. */
export async function generateWorkspaceSshKey(): Promise<GeneratedSshKey> {
  const keypair = await generateKeypair();
  return {
    publicKeyLine: opensshPublicKeyLine(keypair.publicKey, WEB_KEY_COMMENT),
    privateKeyPem: opensshPrivateKeyPem(keypair, WEB_KEY_COMMENT),
  };
}

/** The account's workspace records and machines as the page last listed
 * them. */
export interface HeldLists {
  readonly records: readonly WorkspaceRecord[];
  readonly machines: readonly Machine[];
}

export interface WebLifecycleDeps {
  readonly machines: MachineRoutes;
  readonly records: WebWorkspaceRecords;
  readonly reach: WorkspaceReach;
  /** Asks a workspace how its initial data stands, which a create ends on. */
  readonly routes: Pick<WorkspaceRoutes, "status" | "gettingCurrent">;
  /** The account's settings, whose update settings a new workspace is
   * created with. */
  readonly settings: Pick<WebSettingsDocument, "read">;
  /** Who is signed in to the browser, which the create form is drawn for. */
  readonly session: Pick<WebSession, "current" | "read">;
  /** The account's data key as this tab holds it, or null while it is
   * locked. */
  readonly dataKey: () => Uint8Array | null;
  /** The tab's key once it is known to be the account's, which a create
   * asks for after the connector refused its claim for the key it named. */
  readonly sealingKey: SealingKey;
  /** The key the tab holds for the signed-in account, with its check value,
   * read from nothing; null when it holds none. A create seals under it at
   * once: the connector refuses a claim that names a key other than the
   * account's, and leases nothing. */
  readonly heldSealingKey: () => Promise<CheckedSealingKey | null>;
  /** The records and machines the page already holds, however old, or null
   * before it has listed both. A create checks its name against these and
   * reads nothing: names seldom change, and the connector refuses a claim
   * whose name was taken since. */
  readonly heldLists: () => HeldLists | null;
  /** Called when the connector refuses a claim for the key its record's
   * encrypted part names: the tab's key is to be checked against the
   * account's at once, with its default key read again. */
  readonly onKeyNotCurrent?: () => Promise<void>;
  /** The zone a new workspace is created in, or null where none is known.
   * The running app's is the browser's own. */
  readonly timezone?: () => string | null;
  /** The release channel this browser creates workspaces on. The running
   * app's is the one kept in the browser's cookie. */
  readonly channel?: () => string;
  /** Keeps the channel this browser creates workspaces on. The running
   * app's writes the browser's cookie. */
  readonly writeChannel?: (channel: ReleaseChannelName) => void;
  /** A new workspace's SSH key. The running app generates one in the tab. */
  readonly generateSshKey?: () => Promise<GeneratedSshKey>;
  /** Called when an operation has changed a workspace, with what it did. */
  readonly onChanged?: (workspaceId: string, change: LifecycleChange) => void;
  /** Called when an operation this tab ran on a workspace's machine, or the
   * create of a workspace whose claim answered, has ended, however it ended:
   * the tab is no longer at work on it. */
  readonly onOperationEnded?: (workspaceId: string) => void;
  /** A workspace's name as the page already shows it, or null when it shows
   * none. */
  readonly workspaceNameOf?: (workspaceId: string) => string | null;
  /** What an operation waits on when its caller hands no scheduler. */
  readonly schedule?: Schedule;
  readonly now?: () => number;
  /** Where a create's id is kept for as long as the tab lives, so that the
   * creating page finds its create again after a reload. */
  readonly tabStorage?: Pick<Storage, "getItem" | "setItem" | "removeItem">;
  /** A new id for a create, which has no workspace to be named by yet. */
  readonly newCreateId?: () => string;
}

/** How often a machine's status is read while it stops or starts. */
export const MACHINE_POLL_INTERVAL_MS = 2000;
/** How long a stop or a start is followed. A stop uploads the machine's
 * disks before it counts as stopped, and a start may bring them back. */
export const MACHINE_TRANSITION_LIMIT_MS = 30 * 60 * 1000;
/** How often a workspace that does not answer yet is asked again. */
export const READY_POLL_INTERVAL_MS = 3000;
/** How long a machine that runs is given for its workspace to answer. */
export const READY_LIMIT_MS = 180_000;
/** How often a workspace is asked at an address the tab was handed with its
 * claim. No request to the connector stands before such an ask, and a relay
 * refuses an address no tunnel has claimed at once. */
export const HELD_ADDRESS_POLL_INTERVAL_MS = 300;
/** How long one such ask may take, so that an address that swallows a
 * request costs a few seconds. The first ask a workspace answers makes a
 * connection through its relay, which on a slow link takes seconds: a limit
 * below that would abandon every ask such a browser sends. */
export const HELD_ADDRESS_ASK_LIMIT_MS = 5000;

/** How following a machine ended. */
export type MachineFollowEnd =
  | { readonly kind: "ARRIVED"; readonly machine: Machine }
  | {
      readonly kind: "FAILED";
      /** What went wrong, as a sentence for the page. */
      readonly error: string;
    }
  /** The connector no longer holds the machine. */
  | { readonly kind: "GONE" }
  /** The connector stopped answering: the request that last failed. */
  | { readonly kind: "LOST"; readonly outcome: RequestOutcome };

/** What one reading of a machine says: it has arrived (true), it never will
 * (a sentence saying why), or it may yet (null). */
export type MachineVerdict = true | string | null;

const HTTP_NOT_FOUND = 404;
const HTTP_CONFLICT = 409;
const ACTIVE_STATE = "active";

export const RUNS_ELSEWHERE_SENTENCE =
  "This workspace does not run on Imbue Cloud, so it is destroyed from the Imbue Studio desktop app on the computer that runs it.";

/** What the removal of a workspace a desktop runs itself is refused with. One
 * on a cloud account of the user's own is on no computer. */
function removedFromDesktopSentence(record: WorkspaceRecord): string {
  const ownCloud = ownCloudLabelOf(record);
  return ownCloud === null
    ? RUNS_ELSEWHERE_SENTENCE
    : `This workspace runs on your ${ownCloud} account, so it is destroyed from the Imbue Studio desktop app.`;
}

/** The reach states that asking again can change: nothing answers yet, or
 * the connector could not be asked. */
function isWorthWaitingOn(reach: OwnerReach): boolean {
  return (
    !reach.isOwner &&
    (reach.state === "NOT_ANSWERING" || reach.state === "UNKNOWN")
  );
}

export interface LifecycleContext {
  readonly deps: WebLifecycleDeps;
  readonly now: () => number;
  /** The scheduler an operation waits on: its caller's, or the client's own. */
  scheduleOf(options: { schedule?: Schedule } | undefined): Schedule;
  /** Read the machine until `judge` says it has arrived or never will. */
  followMachine(
    machineId: string,
    judge: (machine: Machine) => MachineVerdict,
    schedule: Schedule,
    limitSentence: string,
  ): Promise<MachineFollowEnd>;
  /** Ask the workspace until this browser is its owner there, it is known
   * that it will not be, or `READY_LIMIT_MS` have passed. With
   * `onAnsweringAtHeldAddress`, the tab was just handed the workspace's
   * address: it asks at it often for as long as that address is used unread
   * (`SHARE_ADDRESS_KEPT_MS`), runs no handoff until the workspace's gateway
   * answers there, and calls the function once when it does and a frame of
   * the page can be loaded there. */
  waitForOwner(
    workspaceId: string,
    schedule: Schedule,
    onAnsweringAtHeldAddress?: () => void,
  ): Promise<OwnerReach>;
  changed(workspaceId: string, change: LifecycleChange): void;
  /** Why the record of a workspace the connector lists no machine for is not
   * written destroyed: the record names a provider other than Imbue Cloud,
   * so the workspace runs where a desktop put it, or the records could not
   * be read. Null for a record whose machine is gone. */
  removalRefusal(workspaceId: string): Promise<FailedResult | null>;
  /** Keep `operation` as the one this tab is running on the workspace's
   * machine, until it ends. */
  track<Kind extends MachineOperationKind>(
    workspaceId: string,
    kind: Kind,
    operation: MachineOperations[Kind],
  ): MachineOperations[Kind];
  /** The operation of `kind` this tab is running on the workspace's machine,
   * for a page that did not start it; null when it runs none. */
  underWay<Kind extends MachineOperationKind>(
    workspaceId: string,
    kind: Kind,
  ): MachineOperations[Kind] | null;
}

/** The steps of bringing a machine up or down. */
export type MachineRunStep = "running" | "done" | "failed";

/** How bringing a machine up or down ended, short of a request that failed. */
export type MachineRunEnd =
  | { readonly outcome: "done" }
  | { readonly outcome: "failed"; readonly error: string };

/** The operations this tab runs on a workspace's machine, by their kind. */
export interface MachineOperations {
  start: Operation<MachineRunStep, MachineRunEnd>;
  stop: Operation<MachineRunStep, MachineRunEnd>;
  restart: Operation<MachineRunStep, MachineRunEnd>;
  destroy: Operation<DestroyStep, DestroyEnd>;
}

export type MachineOperationKind = keyof MachineOperations;

interface Tracked {
  readonly kind: MachineOperationKind;
  readonly operation: MachineOperations[MachineOperationKind];
}

export function createLifecycleContext(
  deps: WebLifecycleDeps,
): LifecycleContext {
  const now = deps.now ?? Date.now;
  const defaultSchedule = deps.schedule ?? browserSchedule;
  // workspace id -> the operation this tab is running on its machine.
  const tracked = new Map<string, Tracked>();

  return {
    deps,
    now,
    scheduleOf: (options) => options?.schedule ?? defaultSchedule,

    async followMachine(machineId, judge, schedule, limitSentence) {
      const deadline = now() + MACHINE_TRANSITION_LIMIT_MS;
      let consecutiveFailures = 0;
      for (;;) {
        const read = await deps.machines.get(machineId);
        if (read.ok) {
          consecutiveFailures = 0;
          const verdict = judge(read.body);
          if (verdict === true) return { kind: "ARRIVED", machine: read.body };
          if (verdict !== null) return { kind: "FAILED", error: verdict };
        } else if (read.status === HTTP_NOT_FOUND) {
          return { kind: "GONE" };
        } else {
          // A read that fails is tolerated for a bounded run: one that can
          // never be answered must not leave the operation running for good.
          consecutiveFailures += 1;
          if (consecutiveFailures >= MAX_CONSECUTIVE_POLL_FAILURES)
            return { kind: "LOST", outcome: read };
        }
        if (now() >= deadline) return { kind: "FAILED", error: limitSentence };
        await waitOn(schedule, MACHINE_POLL_INTERVAL_MS);
      }
    },

    async waitForOwner(workspaceId, schedule, onAnsweringAtHeldAddress) {
      const startedAt = now();
      const deadline = startedAt + READY_LIMIT_MS;
      let hasGatewayAnswered = false;
      for (;;) {
        // Past that time the reach reads the address from the connector
        // again before it asks the workspace, so the wait is paced as any
        // other.
        const isAskedAtHeldAddress =
          onAnsweringAtHeldAddress !== undefined &&
          now() - startedAt < SHARE_ADDRESS_KEPT_MS;
        if (isAskedAtHeldAddress && !hasGatewayAnswered) {
          const answer = await deps.reach.ensureOwner(workspaceId, {
            schedule,
            healthAskLimitMs: HELD_ADDRESS_ASK_LIMIT_MS,
            isHandoffHeldBack: true,
          });
          if (isWorthWaitingOn(answer)) {
            await waitOn(schedule, HELD_ADDRESS_POLL_INTERVAL_MS);
            continue;
          }
          hasGatewayAnswered = true;
          // A gateway that answers a browser with no session, or with
          // another account's, signs in a frame the page loads there.
          if (
            answer.isOwner ||
            answer.state === "NO_SESSION" ||
            answer.state === "NOT_OWNER"
          )
            onAnsweringAtHeldAddress();
        }
        const reach = await deps.reach.ensureOwner(
          workspaceId,
          isAskedAtHeldAddress
            ? { schedule, healthAskLimitMs: HELD_ADDRESS_ASK_LIMIT_MS }
            : { schedule },
        );
        if (!isWorthWaitingOn(reach) || now() >= deadline) return reach;
        await waitOn(
          schedule,
          isAskedAtHeldAddress
            ? HELD_ADDRESS_POLL_INTERVAL_MS
            : READY_POLL_INTERVAL_MS,
        );
      }
    },

    changed(workspaceId, change) {
      deps.onChanged?.(workspaceId, change);
    },

    async removalRefusal(workspaceId) {
      const listed = await deps.records.list();
      if (!listed.ok) return recordRefusal(listed.failure);
      const record = listed.value.find(
        (each) => each.agent_id === workspaceId && each.state === ACTIVE_STATE,
      );
      return record !== undefined && !isImbueCloudRecord(record)
        ? refused(HTTP_CONFLICT, removedFromDesktopSentence(record), {
            code: MANAGED_FROM_DESKTOP_CODE,
          })
        : null;
    },

    track(workspaceId, kind, operation) {
      const entry: Tracked = { kind, operation };
      tracked.set(workspaceId, entry);
      void operation.result.then(() => {
        if (tracked.get(workspaceId) === entry) tracked.delete(workspaceId);
        deps.onOperationEnded?.(workspaceId);
      });
      return operation;
    },

    underWay<Kind extends MachineOperationKind>(
      workspaceId: string,
      kind: Kind,
    ): MachineOperations[Kind] | null {
      const entry = tracked.get(workspaceId);
      return entry?.kind === kind
        ? (entry.operation as MachineOperations[Kind])
        : null;
    },
  };
}
