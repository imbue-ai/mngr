// The web adapter assembled for its own tests: one account at a fake
// connector, one workspace shell behind a fake share gateway, and as many
// browsers as a test opens on them, each with its own tab and device storage.
// A test that reaches a workspace's machine puts a stand-in machine origin
// behind the gateway (`createWorkspaceWithMachine`).

import { AccountsStore } from "../../models/accounts";
import type { AppStores } from "../../models/boot";
import { DeviceResourcesStore } from "../../models/deviceResources";
import { HealthStore } from "../../models/health";
import { NotificationsStore } from "../../models/notifications";
import { ProvidersStore } from "../../models/providers";
import { RequestsStore } from "../../models/requests";
import { UpdatesStore } from "../../models/updates";
import { WorkspacesStore } from "../../models/workspaces";
import { WorkspaceTimezoneStore } from "../../models/workspaceTimezone";
import type { FeedHandlers, PlatformAdapter } from "../adapter";
import type {
  UiHealthMessage,
  UiNotificationsMessage,
  UiWorkspaceStoppedMessage,
} from "../feed/messages";
import { operationEnd } from "../lifecycle/operation";
import {
  decryptRecordSecrets,
  withoutSealedFor,
  encryptRecordSecrets,
} from "./account/recordSecrets";
import type { RecordSecrets } from "./account/recordSecrets";
import type { KeyValueStore } from "./account/rememberedKeys";
import { base64ToBytes } from "./account/secretbox";
import { createWebAdapter } from "./adapter";
import { fakeSentry } from "./bugReports/sentry.testing";
import { SharedStorage } from "./errorReports/browserStorage.testing";
import type { BuiltReporting } from "./errorReports/destination";
import {
  FakeClock,
  FakeConnector,
  OWNER_USER_ID,
  until,
} from "./fakeConnector.testing";
import type { GeneratedSshKey } from "./lifecycle/context";
import {
  begun,
  memoryTabStorage,
  PRIVATE_KEY_PEM,
  PUBLIC_KEY_LINE,
} from "./lifecycle/fakes.testing";
import { FakeMachine, testWorkspaceKey } from "./machine/fakeMachine.testing";
import { finishSignInCallback } from "./signin/callbackPage";
import { memoryOriginStorage, storageKeysOf } from "./signin/callbackStorage.testing";
import { FakeGateway } from "./workspace/fakeGateway.testing";
import { FakeShell } from "./workspace/fakeShell.testing";

export const MASTER_PASSWORD = "correct horse battery staple";

function memoryKeyValueStore(): KeyValueStore {
  const values = new Map<string, unknown>();
  return {
    get: (key) => Promise.resolve(values.get(key)),
    put: (key, value) => {
      values.set(key, value);
      return Promise.resolve();
    },
    delete: (key) => {
      values.delete(key);
      return Promise.resolve();
    },
    clear: () => {
      values.clear();
      return Promise.resolve();
    },
    listKeys: () => Promise.resolve([...values.keys()]),
  };
}

function memoryStorage(): Pick<Storage, "getItem" | "setItem" | "removeItem"> {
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

/** Where the page of a world's browser reports its errors to: the project a
 * build for a development tier names. */
export const WORLD_REPORTING: BuiltReporting = {
  dsn: "https://worldkey@ingest.example/11",
  environment: "development",
};

/** One browser at the connector's page. */
export interface Browser {
  readonly platform: PlatformAdapter;
  readonly stores: AppStores;
  /** What the browser keeps for the page about reporting its errors. */
  readonly reportingStorage: SharedStorage;
  /** The health frames the feed delivered, as "workspace: status". */
  readonly healthFrames: string[];
  /** The workspaces the feed said stopped. */
  readonly stopped: string[];
  /** The notifications frames the feed delivered, oldest first. */
  readonly notificationFrames: UiNotificationsMessage[];
  /** Where the tab keeps the account's data key while it is unlocked. */
  readonly tabKeys: Pick<Storage, "getItem" | "setItem" | "removeItem">;
  /** The release channel the browser's cookie names for a new workspace. */
  channel: string;
  /** How many times the page was loaded again. */
  reloadCount: number;
  /** The pages of the connector's the browser was taken to, oldest first. */
  readonly leftFor: string[];
  /** How many times the page was asked to draw itself again. */
  redrawCount: number;
  isVisible: boolean;
  /** Tell the page it became visible or hidden. */
  setVisible(isVisible: boolean): void;
  /** Start the feed, as the app does once the account is open. */
  startFeed(): void;
  /** Open the account as the gate does: with no question for an account
   * that has no master password, and with `MASTER_PASSWORD` for one that
   * has. */
  openAccount(): Promise<void>;
  /** Give the account `MASTER_PASSWORD` as its first master password, from
   * this browser. */
  setMasterPassword(): Promise<void>;
}

/** The feed of `browser`, with the one poll a test waits on. */
export function feedOf(browser: Browser): { poll(): Promise<void> } {
  return browser.platform.feed as unknown as { poll(): Promise<void> };
}

/** Have the feed of `browser` read everything once more, and wait until the
 * stores hold what it read. */
export async function polled(browser: Browser): Promise<void> {
  await feedOf(browser).poll();
}

/** The account's data key, as an unlocked browser holds it for its tab. */
function dataKeyOf(browser: Browser): Uint8Array {
  const held = browser.tabKeys.getItem("minds-web-dek");
  if (held === null) throw new Error("the browser is locked");
  return base64ToBytes((JSON.parse(held) as { dek: string }).dek);
}

/** How many of `lines` are `line`. */
export function count(lines: readonly string[], line: string): number {
  return lines.filter((each) => each === line).length;
}

export class WebWorld {
  readonly clock = new FakeClock();
  readonly connector = new FakeConnector(this.clock);
  readonly gateway = new FakeGateway();
  readonly shell = new FakeShell();
  /** Where the bug reports the browsers file arrive. */
  readonly sentry = fakeSentry();
  /** The images the browsers hold a local address for, by that address. */
  readonly objectUrls = new Map<string, Blob>();
  private objectUrlCount = 0;
  /** The key a browser generates for a workspace it creates. No machine
   * checks the one a world begins with, which is no key at all. */
  workspaceKey: GeneratedSshKey = {
    publicKeyLine: PUBLIC_KEY_LINE,
    privateKeyPem: PRIVATE_KEY_PEM,
  };
  /** The stand-in machines behind the gateway's machine origin. */
  private readonly machines: FakeMachine[] = [];
  /** What the origin of the web client keeps in the browser's storage, which
   * every tab of it shares. */
  readonly originStorage: Storage = memoryOriginStorage();
  private readonly storageListeners = new Set<(key: string) => void>();

  constructor() {
    this.gateway.shellAnswer = this.shell.answer;
    // A browser that has been to the workspace before: the sign-in handoff
    // is the reach's own to test.
    this.gateway.session = "OWNER";
  }

  /** A provider's redirect ends at the web client's callback address, in a
   * tab of its own: the callback is left in the origin's storage, and every
   * other tab hears of the entry. `isHeard` is whether they do: a tab the
   * browser has frozen hears nothing. Answers the sentence that tab shows. */
  visitCallbackAddress(fragment: string, isHeard = true): string | null {
    const keysBefore = new Set(storageKeysOf(this.originStorage));
    const sentence = finishSignInCallback({
      routePrefix: "/web",
      path: "/web/sign-in-callback",
      fragment,
      storage: this.originStorage,
      now: this.clock.now,
      removeFragment: () => undefined,
      closeTab: () => undefined,
    });
    if (isHeard)
      for (const key of storageKeysOf(this.originStorage))
        if (!keysBefore.has(key)) for (const listener of [...this.storageListeners]) listener(key);
    return sentence;
  }

  /** Open a browser on the world's connector. `address` is the path and
   * query the page was opened at. The browser is another tab of
   * `sameBrowserAs` when one is given, which shares what that browser keeps
   * for the page. */
  openBrowser(address = "/web/", sameBrowserAs?: Browser): Browser {
    const visibilityListeners = new Set<() => void>();
    const browser: Browser = {
      // Set below: the adapter's own callbacks name the browser.
      platform: null as unknown as PlatformAdapter,
      stores: null as unknown as AppStores,
      healthFrames: [],
      stopped: [],
      notificationFrames: [],
      tabKeys: memoryStorage(),
      reportingStorage: sameBrowserAs?.reportingStorage ?? new SharedStorage(),
      channel: "stable",
      reloadCount: 0,
      leftFor: [],
      redrawCount: 0,
      isVisible: true,
      setVisible(isVisible) {
        browser.isVisible = isVisible;
        for (const listener of [...visibilityListeners]) listener();
      },
      startFeed() {
        const handlers: FeedHandlers = {
          stores: browser.stores,
          expectedSchemaVersion: null,
          onHealthChanged: (message: UiHealthMessage) =>
            browser.healthFrames.push(`${message.agent_id}: ${message.status}`),
          onWorkspaceStopped: (message: UiWorkspaceStoppedMessage) =>
            browser.stopped.push(message.agent_id),
          onNotificationsChanged: (message: UiNotificationsMessage) =>
            browser.notificationFrames.push(message),
        };
        browser.platform.feed.start(handlers);
      },
      async openAccount() {
        const access = browser.platform.account.access;
        const read = await access.read();
        if (read.kind === "OPEN") return;
        if (read.kind !== "LOCKED")
          throw new Error(`the account is ${read.kind}`);
        const unlocked = await browser.platform.account.masterPassword.unlock(
          read.accountId,
          MASTER_PASSWORD,
          false,
        );
        if (!unlocked.ok) throw new Error(unlocked.refusal.message);
      },
      async setMasterPassword() {
        await browser.openAccount();
        const set = await browser.platform.account.masterPassword.set(
          OWNER_USER_ID,
          MASTER_PASSWORD,
        );
        if (!set.ok) throw new Error(set.refusal.message);
      },
    };
    const remembered = memoryKeyValueStore();
    const seen = memoryStorage();
    const platform = createWebAdapter({
      fetch: this.connector.fetcher,
      fetchWorkspace: this.gateway.fetchWorkspace,
      openHiddenFrame: this.gateway.openHiddenFrame,
      fetchAddress: this.connector.sandboxHost.fetch,
      schedule: this.clock.schedule,
      now: this.clock.now,
      deployId: this.connector.deployId,
      routePrefix: "/web",
      currentAddress: () => address,
      dataKey: {
        session: browser.tabKeys,
        seen,
        openRemembered: () => Promise.resolve(remembered),
      },
      tabStorage: memoryTabStorage(),
      generateSshKey: () => Promise.resolve(this.workspaceKey),
      timezone: () => "Europe/Berlin",
      createObjectUrl: (image) => {
        this.objectUrlCount += 1;
        const address = `blob:web-world/${this.objectUrlCount}`;
        this.objectUrls.set(address, image);
        return address;
      },
      revokeObjectUrl: (address) => {
        this.objectUrls.delete(address);
      },
      channel: () => browser.channel,
      writeChannel: (channel) => {
        browser.channel = channel;
      },
      isVisible: () => browser.isVisible,
      onVisibilityChange: (listener) => {
        visibilityListeners.add(listener);
        return () => visibilityListeners.delete(listener);
      },
      callbackStorage: this.originStorage,
      onCallbackStored: (listener) => {
        this.storageListeners.add(listener);
        return () => this.storageListeners.delete(listener);
      },
      reloadPage: () => {
        browser.reloadCount += 1;
      },
      leaveFor: (url) => {
        browser.leftFor.push(url);
      },
      redraw: () => {
        browser.redrawCount += 1;
      },
      builtReporting: WORLD_REPORTING,
      reportingStorage: browser.reportingStorage.tab(),
      search: () => "",
      fetchSentry: this.sentry.fetch,
      userAgent: "Mozilla/5.0 (X11; Linux x86_64) World/1.0",
    });
    const workspaces = new WorkspacesStore(platform);
    Object.assign(browser, {
      platform,
      stores: {
        workspaces,
        health: new HealthStore(),
        requests: new RequestsStore(platform),
        notifications: new NotificationsStore(),
        accounts: new AccountsStore(),
        providers: new ProvidersStore(),
        updates: new UpdatesStore(
          (agentId) => workspaces.entryByAnyId(agentId)?.liveness ?? "",
          platform,
        ),
        deviceResources: new DeviceResourcesStore(),
        timezones: new WorkspaceTimezoneStore({ platform }),
      } satisfies AppStores,
    });
    return browser;
  }

  /** The decrypted contents of the encrypted part of a workspace's record,
   * opened with the account's data key as `browser` holds it, without the
   * record the part names. */
  async recordSecrets(
    browser: Browser,
    workspaceId: string,
  ): Promise<RecordSecrets> {
    const stored = this.connector.records.get(workspaceId);
    const encrypted = stored?.["encrypted_secrets"];
    if (typeof encrypted !== "string")
      throw new Error(`the record of ${workspaceId} has no encrypted part`);
    return withoutSealedFor(
      await decryptRecordSecrets(dataKeyOf(browser), encrypted),
    );
  }

  /** Write the encrypted part of a workspace's record at the connector, as
   * another client of the account does: `browser` is told nothing, and holds
   * the account's data key the part is sealed with. */
  async writeRecordSecrets(
    browser: Browser,
    workspaceId: string,
    change: (held: RecordSecrets) => RecordSecrets,
  ): Promise<void> {
    const secrets = change(await this.recordSecrets(browser, workspaceId));
    this.connector.writeRecord(workspaceId, {
      encrypted_secrets: await encryptRecordSecrets(
        dataKeyOf(browser),
        secrets,
      ),
    });
  }

  /** Put a stand-in machine behind the gateway's machine origin: the claim
   * of the next create answers its answer key, and the workspace is created
   * with a key the machine lets sign. Its audience is the next machine's. */
  async addMachine(): Promise<FakeMachine> {
    const key = await testWorkspaceKey();
    this.workspaceKey = {
      publicKeyLine: key.publicKeyLine,
      privateKeyPem: key.privateKeyPem,
    };
    const machine = await FakeMachine.create("", this.clock.now);
    machine.authorize(key.publicKeyLine);
    this.connector.doorwayAnswerKeyLine = machine.answerKeyLine;
    this.machines.push(machine);
    // One gateway stands in for every workspace's, so a request finds its
    // machine by the audience it names.
    this.gateway.serveMachine((request) => {
      const audience = new Headers(request.init.headers).get("X-Exec-Audience");
      const named = this.machines.find(
        (held) => `vm:${held.hostId}` === audience,
      );
      return (named ?? machine).answer(request);
    });
    return machine;
  }

  /** Create a workspace from `browser` whose machine is a stand-in behind
   * the gateway's machine origin. */
  async createWorkspaceWithMachine(
    browser: Browser,
    name = "Alpha",
  ): Promise<{ workspaceId: string; machine: FakeMachine }> {
    const machine = await this.addMachine();
    const end = await operationEnd(
      begun(
        await browser.platform.lifecycle.creation.create({ host_name: name }),
      ),
    );
    if (!end.ok || end.body.outcome !== "done")
      throw new Error(`the create did not finish: ${JSON.stringify(end)}`);
    const made = this.connector.machines[this.connector.machines.length - 1];
    machine.hostId = made.host_id;
    return { workspaceId: made.agent_id, machine };
  }

  /** Wait until every sign-in sandbox has answered what it was asked and the
   * tab has acted on the answers. A sandbox answers off the clock, so a test
   * moves the clock on only once this has passed. */
  async sandboxesSettled(): Promise<void> {
    await until(() =>
      this.connector.sandboxHost.sandboxes.every((sandbox) => sandbox.isIdle),
    );
    await new Promise<void>((resolve) => setTimeout(resolve, 3));
  }

  /** Move the clock on a second at a time, for as long as `ending` has not
   * settled: a sign-in is followed by asking its sandbox once a second. */
  async followed<T>(ending: Promise<T>): Promise<T> {
    let isEnded = false;
    const mark = (): void => {
      isEnded = true;
    };
    void ending.then(mark, mark);
    for (let turn = 0; turn < 50 && !isEnded; turn += 1) {
      await this.sandboxesSettled();
      if (!isEnded) await this.clock.advance(1000);
    }
    return ending;
  }

  /** Wait until the shell has received `line`. */
  async untilShellHeard(line: string): Promise<void> {
    await until(() => this.shell.lines.includes(line));
  }
}
