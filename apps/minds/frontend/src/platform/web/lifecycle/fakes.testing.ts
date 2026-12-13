// What the web's lifecycle client is built over in its own tests: the fake
// connector, the web's real record code on top of it, and fakes of the parts
// the lifecycle client is handed (the workspace's reach, and what a new
// workspace's status says of its initial data).

import type { Operation, OperationProgress } from "../../lifecycle/operation";
import type { ClientResult } from "../../result";
import type {
  WorkspaceInitialData,
  WorkspaceStatusRead,
} from "../../workspace/routes";
import type { HeldAccountKey, SealingKey } from "../account/dataKey";
import type { AccountKeyState } from "../account/recordChanges";
import { keyCheckOf } from "../account/secretbox";
import { createWebSession } from "../account/session";
import type { ResolvedAccountSettings } from "../account/settingsDocument";
import { createWebWorkspaceRecords } from "../account/workspaceRecords";
import {
  FakeClock,
  FakeConnector,
  OWNER_USER_ID,
  SHELL_LABEL,
  WORKSPACE_DOMAIN,
} from "../fakeConnector.testing";
import type {
  OwnerReach,
  OwnerReachOptions,
  WorkspaceAddressBook,
  WorkspaceReach,
  WorkspaceShareAddress,
} from "../workspace/reach";
import { createWebConnectorFetcher } from "../transport";
import { createWebLifecycleClient } from "./client";
import type { WebLifecycleClient } from "./client";
import type { HeldLists, LifecycleChange, WebLifecycleDeps } from "./context";
import { createMachineRoutes } from "./machines";

export const DATA_KEY = Uint8Array.from({ length: 32 }, (_, i) => i);
export const PUBLIC_KEY_LINE =
  "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFake minds-web";
export const PRIVATE_KEY_PEM =
  "-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n-----END OPENSSH PRIVATE KEY-----\n";

/** `key()` as a tab holds it for the fakes' account (`OWNER_USER_ID`), in
 * `keyState`. */
export function heldAccountKey(
  key: () => Uint8Array | null,
  keyState: AccountKeyState,
): () => HeldAccountKey | null {
  return () => {
    const held = key();
    return held === null
      ? null
      : { userId: OWNER_USER_ID, key: held, keyState };
  };
}

/** A sealing key that is `key()` as it stands, with no stored bundle to
 * check it against, for an account in `keyState`. */
export function uncheckedSealingKey(
  key: () => Uint8Array | null,
  keyState: AccountKeyState,
): SealingKey {
  return async () => {
    const held = key();
    return {
      ok: true,
      status: 200,
      body:
        held === null
          ? null
          : {
              userId: OWNER_USER_ID,
              key: held,
              keyCheck: await keyCheckOf(held),
              keyState,
            },
    };
  };
}

/** A promise nothing settles: where a tab that was closed stopped. */
export function never<T>(): Promise<T> {
  return new Promise(() => undefined);
}

function notOwner(
  state: Exclude<OwnerReach, { isOwner: true }>["state"],
): OwnerReach {
  return { isOwner: false, state, detail: `the workspace is ${state}` };
}

/** A workspace's reach whose answers the test sets. */
export class FakeReach implements WorkspaceReach {
  /** What each workspace answers; one with no entry answers its owner. */
  readonly states = new Map<
    string,
    Exclude<OwnerReach, { isOwner: true }>["state"] | "HANGS"
  >();
  /** What a workspace with no entry of its own answers; its owner when null. */
  fallback: Exclude<OwnerReach, { isOwner: true }>["state"] | "HANGS" | null =
    null;
  /** The workspaces asked to make this browser their owner, in order. */
  readonly asked: string[] = [];
  /** The limit each of those asks named for its ask of the workspace's
   * gateway, in order; undefined for an ask that named none. */
  readonly askLimits: (number | undefined)[] = [];
  /** The workspaces whose gateway was asked with the handoff held back, in
   * order, and the limit each of those asks named. */
  readonly gatewayAsked: string[] = [];
  readonly gatewayAskLimits: (number | undefined)[] = [];
  readonly forgotten: string[] = [];
  private readonly known = new Map<string, WorkspaceShareAddress>();

  readonly addresses: WorkspaceAddressBook = {
    get: (workspaceId) => this.known.get(workspaceId) ?? null,
    all: () => this.known,
    learn: (workspaceId, address) => {
      this.known.set(workspaceId, address);
    },
  };

  readonly browser = {
    isUnsupported: () => false,
    onUnsupported: () => () => undefined,
  };

  readonly carriersOwnAnswer = () => null;

  ensureOwner(
    workspaceId: string,
    options?: OwnerReachOptions,
  ): Promise<OwnerReach> {
    const state = this.states.get(workspaceId) ?? this.fallback;
    if (options?.isHandoffHeldBack === true) {
      this.gatewayAsked.push(workspaceId);
      this.gatewayAskLimits.push(options.healthAskLimitMs);
      if (state === "HANGS") return never();
      // A workspace that would answer its owner has no session for this
      // browser until a handoff has run.
      return Promise.resolve(notOwner(state ?? "NO_SESSION"));
    }
    this.asked.push(workspaceId);
    this.askLimits.push(options?.healthAskLimitMs);
    if (state === "HANGS") return never();
    return Promise.resolve(
      state === null
        ? {
            isOwner: true,
            address: {
              hostId: "host-fake",
              domain: WORKSPACE_DOMAIN,
              entryLabel: SHELL_LABEL,
            },
            shellOrigin: `https://${SHELL_LABEL}.${WORKSPACE_DOMAIN}`,
            isShellReady: true,
            serviceLabels: { system_interface: SHELL_LABEL },
            gatewayOrigin: null,
            machineOrigin: null,
          }
        : notOwner(state),
    );
  }

  probe(): never {
    throw new Error("the lifecycle client does not probe");
  }

  shellFetcher(): never {
    throw new Error("the lifecycle client sends a workspace nothing itself");
  }

  gatewayFetcher(): never {
    throw new Error("the lifecycle client sends a gateway nothing itself");
  }

  machineFetcher(): never {
    throw new Error("the lifecycle client sends a machine nothing itself");
  }

  findMachineOrigin(): never {
    throw new Error("the lifecycle client sends a machine nothing itself");
  }

  gatewayOriginOf(): null {
    return null;
  }

  forget(workspaceId: string): void {
    this.forgotten.push(workspaceId);
    this.known.delete(workspaceId);
  }
}

export const APPLIED: WorkspaceInitialData = {
  state: "APPLIED",
  detail: "",
  appliedAt: 1_800_000_000,
};

/** What each new workspace's status says, which the test sets. */
export class FakeStatuses {
  /** How each workspace's initial data stands; one with no entry applied
   * it. Null is a status without the member, and "UNREACHED" a workspace
   * whose status goes unanswered. */
  readonly initialData = new Map<
    string,
    WorkspaceInitialData | null | "UNREACHED" | "TOO_NEW"
  >();
  /** The workspaces asked, in order. */
  readonly asked: string[] = [];
  readonly gettingCurrent = "RELOAD_PAGE" as const;

  status(workspaceId: string): Promise<WorkspaceStatusRead> {
    this.asked.push(workspaceId);
    const said = this.initialData.has(workspaceId)
      ? this.initialData.get(workspaceId)
      : APPLIED;
    if (said === "UNREACHED")
      return Promise.resolve({
        reach: "NOT_REACHED",
        status: null,
        failureDetail: "no answer came",
        isTooNew: false,
        isLoginLapsed: false,
      });
    if (said === "TOO_NEW")
      return Promise.resolve({
        reach: "SERVED",
        status: null,
        failureDetail: "",
        isTooNew: true,
        isLoginLapsed: false,
      });
    return Promise.resolve({
      reach: "SERVED",
      status: {
        templateRef: "minds-v1.2.3",
        operations: new Set<string>(),
        compatibility: 1,
        initialData: said ?? null,
      },
      failureDetail: "",
      isTooNew: false,
      isLoginLapsed: false,
    });
  }
}

export const ACCOUNT_SETTINGS = {
  auto_update_workspaces: true,
  update_window_start_hour: 2,
  update_window_end_hour: 5,
} as ResolvedAccountSettings;

/** Everything a tab holds: its lifecycle client, and the fakes it is over. */
export interface Tab {
  readonly lifecycle: WebLifecycleClient;
  readonly reach: FakeReach;
  readonly statuses: FakeStatuses;
  readonly changes: string[];
  /** The key of the next workspace this tab creates; a promise nothing
   * settles for a tab that closes before it asks for a machine. */
  generateSshKey: NonNullable<WebLifecycleDeps["generateSshKey"]>;
  isUnlocked: boolean;
  /** What a check of the tab's key against the account's stored bundle
   * answers; the key the tab holds, until a test says otherwise. */
  sealingKey: SealingKey;
  /** The key the tab seals a new workspace's record under, read from
   * nothing: the key it holds, until a test says otherwise. */
  heldSealingKey: WebLifecycleDeps["heldSealingKey"];
  /** The records and machines the tab's page last listed; null for a page
   * that has listed none, whose create reads them. */
  heldLists: HeldLists | null;
  /** How many times the tab was told to check its key at once, because the
   * connector refused a claim for the key it named. */
  keyCheckCount: number;
}

/** One account's connector and what is kept with its records, which every
 * tab of a test shares, and the tabs opened on it. The account has no master
 * password, and its default key is the key every tab holds. */
export class World {
  readonly clock = new FakeClock();
  readonly connector = new FakeConnector(this.clock);
  /** How a tab reaches the connector: as the running app does. */
  readonly fetcher = createWebConnectorFetcher({
    fetch: this.connector.fetcher,
    deployId: "deploy-1",
  });
  readonly records = createWebWorkspaceRecords(
    this.fetcher,
    heldAccountKey(() => DATA_KEY, "DEFAULT"),
    uncheckedSealingKey(() => DATA_KEY, "DEFAULT"),
  );
  /** Whether the account's settings document can be read. */
  isSettingsReadable = true;
  /** The zone the browser of every tab names, or null for one that names none. */
  browserTimezone: string | null = "Europe/Berlin";
  /** What the account's settings document answers. */
  accountSettings: ResolvedAccountSettings = ACCOUNT_SETTINGS;
  private createCount = 0;

  constructor() {
    this.connector.defaultKey = DATA_KEY;
  }

  /** Open a tab. `tabStorage` is what a reload of one tab keeps; a tab
   * opened without it is another tab, or another browser. */
  openTab(
    tabStorage: WebLifecycleDeps["tabStorage"] = memoryTabStorage(),
    workspaceNameOf?: WebLifecycleDeps["workspaceNameOf"],
  ): Tab {
    const reach = new FakeReach();
    const statuses = new FakeStatuses();
    const changes: string[] = [];
    const tab: Tab = {
      reach,
      statuses,
      changes,
      isUnlocked: true,
      sealingKey: uncheckedSealingKey(
        () => (tab.isUnlocked ? DATA_KEY : null),
        "DEFAULT",
      ),
      heldSealingKey: async () =>
        tab.isUnlocked
          ? {
              userId: OWNER_USER_ID,
              key: DATA_KEY,
              keyCheck: await keyCheckOf(DATA_KEY),
              keyState: "DEFAULT",
            }
          : null,
      heldLists: null,
      keyCheckCount: 0,
      generateSshKey: () =>
        Promise.resolve({
          publicKeyLine: PUBLIC_KEY_LINE,
          privateKeyPem: PRIVATE_KEY_PEM,
        }),
      lifecycle: createWebLifecycleClient({
        machines: createMachineRoutes(this.fetcher),
        records: this.records,
        reach,
        routes: statuses,
        settings: {
          read: () =>
            Promise.resolve(
              this.isSettingsReadable
                ? { ok: true, status: 200, body: this.accountSettings }
                : { ok: false, status: 503, body: null },
            ),
        },
        session: createWebSession(this.fetcher),
        dataKey: () => (tab.isUnlocked ? DATA_KEY : null),
        sealingKey: () => tab.sealingKey(),
        heldSealingKey: () => tab.heldSealingKey(),
        heldLists: () => tab.heldLists,
        onKeyNotCurrent: () => {
          tab.keyCheckCount += 1;
          return Promise.resolve();
        },
        timezone: () => this.browserTimezone,
        channel: () => "beta",
        generateSshKey: () => tab.generateSshKey(),
        onChanged: (workspaceId: string, change: LifecycleChange) => {
          changes.push(`${change} ${workspaceId}`);
        },
        schedule: this.clock.schedule,
        now: this.clock.now,
        tabStorage,
        workspaceNameOf,
        newCreateId: () => {
          this.createCount += 1;
          return `create-${this.createCount}`;
        },
      }),
    };
    return tab;
  }
}

export function memoryTabStorage(): NonNullable<
  WebLifecycleDeps["tabStorage"]
> {
  const values = new Map<string, string>();
  return {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => {
      values.set(key, value);
    },
    removeItem: (key) => {
      values.delete(key);
    },
  };
}

/** Every step an operation has reported so far, oldest first. */
export function stepsOf<Step extends string>(
  operation: Operation<Step, unknown>,
): Step[] {
  let steps: Step[] = [];
  operation.subscribe((progress: OperationProgress<Step>) => {
    steps = [...progress.earlierSteps, progress.step];
  })();
  return steps;
}

/** Wait on `pending` while the clock is moved on by `ms`. */
export async function after<T>(
  clock: FakeClock,
  ms: number,
  pending: Promise<T>,
): Promise<T> {
  await clock.advance(ms);
  return pending;
}

/** A started operation, or a failure of the test when it was refused. */
export function begun<T>(started: ClientResult<T>): T {
  if (!started.ok)
    throw new Error(
      `the operation was refused: ${started.status} ${JSON.stringify(started.body)}`,
    );
  return started.body;
}

/** A refusal, or a failure of the test when there was none. */
export function refusalOf<T>(result: ClientResult<T>) {
  if (result.ok) throw new Error("expected a refusal");
  return result;
}
