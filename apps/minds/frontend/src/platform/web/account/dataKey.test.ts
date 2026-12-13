// The data key store over the fake connector, which keeps the connector's
// rules for the default key, the bundle, a rekey and the key a write names,
// with a fake IndexedDB and a sessionStorage of the suite's own.

import "fake-indexeddb/auto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { stubLocalStorage, stubSessionStorage } from "../../../testing";
import type { Fetcher } from "../../result";
import {
  connectorKeyCheckOf,
  FakeClock,
  FakeConnector,
  OWNER_DEFAULT_KEY,
} from "../fakeConnector.testing";
import { createDataKeyStore } from "./dataKey";
import type { DataKeyStore } from "./dataKey";
import {
  decryptRecordSecrets,
  encryptRecordSecrets,
  recordPartSealedFor,
  UnreadableRecordSecretsError,
} from "./recordSecrets";
import { REKEY_REBUILD_LIMIT } from "./rekey";
import { openRememberedKeys } from "./rememberedKeys";
import {
  aeadEncrypt,
  bytesToBase64,
  deriveKek,
  generateDek,
  keyCheckOf,
  randomBytes,
  unwrapBundle,
} from "./secretbox";
import type { KeyBundle } from "./secretbox";

const ALICE = "user-alice";
const BOB = "user-bob";
const SESSION_KEY = "minds-web-dek";
const GET_BUNDLE = "GET /sync/bundle";
const GET_DEFAULT_KEY = "GET /sync/default-key";
const GET_SEALED_BLOBS = "GET /sync/sealed-blobs";
const POST_REKEY = "POST /sync/rekey";
const DEFAULT_KEY_B64 = bytesToBase64(OWNER_DEFAULT_KEY);
// A derivation at the costs a build writes with takes about a second here,
// and many times that while the whole suite runs beside it.
const SEVERAL_DERIVATIONS_MS = 60_000;

/** A bundle that wraps `dek` under `password` at costs low enough for a test
 * to unlock it many times. One a desktop from before the check value stored
 * carries none. */
async function bundleOf(
  dek: Uint8Array,
  password: string,
  options: { keyEpoch?: number; hasKeyCheck?: boolean } = {},
): Promise<KeyBundle> {
  const saltB64 = bytesToBase64(randomBytes(16));
  const costs = { timeCost: 1, memoryKib: 1024, parallelism: 1 };
  const kek = await deriveKek(password, { saltB64, ...costs });
  return {
    kdf_salt: saltB64,
    kdf_time_cost: costs.timeCost,
    kdf_memory_kib: costs.memoryKib,
    kdf_parallelism: costs.parallelism,
    wrapped_dek: bytesToBase64(await aeadEncrypt(kek, dek)),
    key_epoch: options.keyEpoch ?? 1,
    ...(options.hasKeyCheck === false
      ? {}
      : { key_check: await keyCheckOf(dek) }),
  };
}

function connectorStoring(bundle: KeyBundle | null): FakeConnector {
  const connector = new FakeConnector(new FakeClock());
  connector.keyBundle = bundle === null ? null : { ...bundle };
  return connector;
}

function storedBundle(connector: FakeConnector): KeyBundle {
  if (connector.keyBundle === null)
    throw new Error("the connector stores no bundle");
  return connector.keyBundle as unknown as KeyBundle;
}

/** A store over a connector that holds the bundle of `dek` under `password`. */
async function storeWithPassword(
  dek: Uint8Array,
  password: string,
): Promise<{ store: DataKeyStore; connector: FakeConnector }> {
  const connector = connectorStoring(await bundleOf(dek, password));
  return { store: createDataKeyStore(connector.fetcher), connector };
}

/** A fetcher that runs `before` just before the first request for `line`
 * reaches the connector: what another client did meanwhile. */
function withAnotherClient(
  connector: FakeConnector,
  line: string,
  before: () => void,
  times = 1,
): Fetcher {
  let left = times;
  return (path, init) => {
    const isLine = `${init?.method ?? "GET"} ${path.split("?")[0]}` === line;
    if (isLine && left > 0) {
      left -= 1;
      before();
    }
    return connector.fetcher(path, init);
  };
}

function count(connector: FakeConnector, line: string): number {
  return connector
    .lines()
    .filter((sent) => sent === line || sent.startsWith(`${line}?`)).length;
}

async function rememberedEntries(): Promise<Record<string, unknown>> {
  const store = await openRememberedKeys();
  const entries: Record<string, unknown> = {};
  for (const key of await store.listKeys()) entries[key] = await store.get(key);
  return entries;
}

function b64(dek: Uint8Array | null): string | null {
  return dek === null ? null : bytesToBase64(dek);
}

/** The key a load answered, as base64; null when the account has to unlock. */
async function loadedKey(
  store: DataKeyStore,
  userId: string,
): Promise<string | null> {
  const loaded = await store.loadForAccount(userId);
  if (!loaded.ok) throw new Error(`the load failed (HTTP ${loaded.status})`);
  return b64(loaded.body.key);
}

/** The record of a workspace on Imbue Cloud whose encrypted part holds
 * `secrets` under `key`; its workspace id. */
async function addImbueCloudRecord(
  connector: FakeConnector,
  key: Uint8Array,
  secrets: Record<string, unknown>,
): Promise<string> {
  const id = connector.addMachine("garden").agent_id;
  connector.writeRecord(id, {
    encrypted_secrets: await encryptRecordSecrets(key, secrets),
  });
  return id;
}

/** The record of a workspace a desktop runs on the user's own computer,
 * with an encrypted part under `key`; its workspace id. */
async function addLocalRecord(
  connector: FakeConnector,
  key: Uint8Array,
): Promise<string> {
  const id = "agent-local-1";
  connector.records.set(id, {
    host_id: "host-local-1",
    agent_id: id,
    display_name: "shed",
    provider_kind: "docker",
    state: "active",
    encrypted_secrets: await encryptRecordSecrets(key, { restic_env: "x" }),
    revision: 3,
  });
  return id;
}

function secretsOf(
  connector: FakeConnector,
  workspaceId: string,
  key: Uint8Array,
): Promise<Record<string, unknown>> {
  return decryptRecordSecrets(
    key,
    connector.records.get(workspaceId)?.["encrypted_secrets"] as string,
  );
}

/** The default key the connector derives once its secret has been rotated. */
const ROTATED_DEFAULT_KEY = Uint8Array.from({ length: 32 }, (_, i) => 0x40 + i);

/** The rekeys the connector received, refused or not. */
function rekeysSent(connector: FakeConnector): Record<string, unknown>[] {
  return connector.sent
    .filter((request) => `${request.method} ${request.path}` === POST_REKEY)
    .map((request) => request.body ?? {});
}

function namedKeyOf(rekey: Record<string, unknown>): unknown {
  return rekey["sealing_key_check"];
}

let session: Map<string, string>;
let seenNotes: Map<string, string>;

beforeEach(() => {
  session = stubSessionStorage();
  seenNotes = stubLocalStorage();
});

afterEach(async () => {
  await (await openRememberedKeys()).clear();
  vi.unstubAllGlobals();
});

describe("an account with no master password", () => {
  it("opens with the default key the connector hands its owner, and asks nothing", async () => {
    const connector = connectorStoring(null);
    const store = createDataKeyStore(connector.fetcher);

    const loaded = await store.loadForAccount(ALICE);

    expect(loaded).toMatchObject({ ok: true, body: { keyState: "DEFAULT" } });
    expect(b64(store.currentFor(ALICE))).toBe(DEFAULT_KEY_B64);
    expect(store.keyStateFor(ALICE)).toBe("DEFAULT");
  });

  it("keeps the default key in the tab, marked as that, and never among the keys the device remembers", async () => {
    const store = createDataKeyStore(connectorStoring(null).fetcher);

    await store.loadForAccount(ALICE);

    expect(JSON.parse(session.get(SESSION_KEY) ?? "{}")).toEqual({
      user_id: ALICE,
      dek: DEFAULT_KEY_B64,
      is_default_key: true,
    });
    expect(await rememberedEntries()).toEqual({});
  });

  it("reads the default key again each time the page loads, and holds the one it is then answered", async () => {
    const connector = connectorStoring(null);
    const store = createDataKeyStore(connector.fetcher);
    await store.loadForAccount(ALICE);
    const answeredNext = generateDek();
    connector.defaultKey = answeredNext;

    expect(await loadedKey(store, ALICE)).toBe(bytesToBase64(answeredNext));

    expect(count(connector, GET_DEFAULT_KEY)).toBe(2);
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(answeredNext));
  });

  it("answers the key to seal under with its check value, and does not read a default key it holds again", async () => {
    const connector = connectorStoring(null);
    const store = createDataKeyStore(connector.fetcher);
    await store.loadForAccount(ALICE);

    const sealing = await store.sealingKeyFor(ALICE);

    expect(sealing).toMatchObject({
      ok: true,
      body: {
        keyState: "DEFAULT",
        keyCheck: connectorKeyCheckOf(OWNER_DEFAULT_KEY),
      },
    });
    expect(b64(sealing.ok ? (sealing.body?.key ?? null) : null)).toBe(
      DEFAULT_KEY_B64,
    );
    expect(count(connector, GET_DEFAULT_KEY)).toBe(1);
    expect(count(connector, GET_BUNDLE)).toBe(2);
  });

  it("reads the default key for a tab about to seal that holds none", async () => {
    const connector = connectorStoring(null);
    const store = createDataKeyStore(connector.fetcher);

    expect(await store.sealingKeyFor(ALICE)).toMatchObject({
      ok: true,
      body: { keyState: "DEFAULT" },
    });
    expect(b64(store.currentFor(ALICE))).toBe(DEFAULT_KEY_B64);
  });

  it("reports a connector that cannot answer the default key, and holds nothing", async () => {
    const connector = connectorStoring(null);
    connector.defaultKey = null;
    const store = createDataKeyStore(connector.fetcher);

    expect(await store.loadForAccount(ALICE)).toMatchObject({
      ok: false,
      status: 503,
      body: { detail: { code: "default_key_unavailable" } },
    });
    expect(store.currentFor(ALICE)).toBeNull();
  });

  it("holds nothing of an answer that is no 32-byte key", async () => {
    const connector = connectorStoring(null);
    connector.defaultKey = new Uint8Array(16);
    const store = createDataKeyStore(connector.fetcher);

    expect(await store.loadForAccount(ALICE)).toMatchObject({ ok: false });
    expect(store.currentFor(ALICE)).toBeNull();
  });

  it("does not follow the connector's word that a master password it has seen is gone: it keeps what it holds, hands out no key, and reads no default key", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", true);
    const rememberedBefore = await rememberedEntries();
    connector.keyBundle = null;

    const loaded = await store.loadForAccount(ALICE);

    expect(loaded).toMatchObject({
      ok: true,
      body: { keyState: "REMOVED_ELSEWHERE", key: null },
    });
    expect(await store.sealingKeyFor(ALICE)).toMatchObject({
      ok: true,
      body: null,
    });
    expect(store.heldKeyFor(ALICE)).toBeNull();
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
    expect(await rememberedEntries()).toEqual(rememberedBefore);
    expect(count(connector, GET_DEFAULT_KEY)).toBe(0);
  });

  it("hands out the key it holds for sealing, with its check value, and reads nothing to do so", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", false);
    const sentBefore = connector.sent.length;

    const sealing = await store.heldSealingKeyFor(ALICE);

    expect(sealing).toMatchObject({
      userId: ALICE,
      keyState: "PROTECTED",
      keyCheck: await keyCheckOf(dek),
    });
    expect(b64(sealing?.key ?? null)).toBe(bytesToBase64(dek));
    expect(connector.sent.length).toBe(sentBefore);
    expect(await store.heldSealingKeyFor("user-of-another-account")).toBeNull();
  });

  it("hands out no key for sealing while the connector stores no master password for an account it has seen one for", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );
    await store.unlock(ALICE, "hunter22", false);
    connector.keyBundle = null;
    await store.loadForAccount(ALICE);

    expect(await store.heldSealingKeyFor(ALICE)).toBeNull();
  });

  it("holds the key again, with nothing lost, once the connector stores the bundle again", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", false);
    const bundle = storedBundle(connector);
    connector.keyBundle = null;
    await store.loadForAccount(ALICE);

    connector.keyBundle = { ...bundle };

    expect(await loadedKey(store, ALICE)).toBe(bytesToBase64(dek));
    expect(store.heldKeyFor(ALICE)).toMatchObject({ keyState: "PROTECTED" });
  });

  it("follows the removal once it is confirmed: it drops the key it kept, from the tab and from the device, and holds the default key", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );
    await store.unlock(ALICE, "hunter22", true);
    connector.keyBundle = null;
    await store.loadForAccount(ALICE);

    expect(await store.confirmRemoval(ALICE)).toEqual({ ok: true });

    expect(b64(store.currentFor(ALICE))).toBe(DEFAULT_KEY_B64);
    expect(store.heldKeyFor(ALICE)).toMatchObject({ keyState: "DEFAULT" });
    expect(await rememberedEntries()).toEqual({});
    // The browser no longer takes the account for one with a master password.
    expect(await store.loadForAccount(ALICE)).toMatchObject({
      ok: true,
      body: { keyState: "DEFAULT" },
    });
  });

  it("changes nothing when a removal is confirmed and the connector cannot answer the default key", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", true);
    const rememberedBefore = await rememberedEntries();
    connector.keyBundle = null;
    await store.loadForAccount(ALICE);
    connector.defaultKey = null;

    expect(await store.confirmRemoval(ALICE)).toEqual({
      ok: false,
      failure: { kind: "DEFAULT_KEY_UNAVAILABLE" },
    });

    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
    expect(await rememberedEntries()).toEqual(rememberedBefore);
    expect(await store.loadForAccount(ALICE)).toMatchObject({
      ok: true,
      body: { keyState: "REMOVED_ELSEWHERE", key: null },
    });
  });

  it("drops nothing when a removal is confirmed for an account that has a master password after all", async () => {
    const dek = generateDek();
    const { store } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", false);

    expect(await store.confirmRemoval(ALICE)).toEqual({ ok: true });

    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });

  it("opens with no question in a browser that removed the master password itself", async () => {
    const dek = generateDek();
    const { store } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", false);

    expect(await store.removePassword(ALICE)).toEqual({ ok: true });

    expect(await store.loadForAccount(ALICE)).toMatchObject({
      ok: true,
      body: { keyState: "DEFAULT" },
    });
  });

  it("stops handing out the default key once a master password was set elsewhere, and locks the tab", async () => {
    const connector = connectorStoring(null);
    const store = createDataKeyStore(connector.fetcher);
    await store.loadForAccount(ALICE);
    connector.keyBundle = { ...(await bundleOf(generateDek(), "elsewhere")) };

    expect(await store.sealingKeyFor(ALICE)).toEqual({
      ok: true,
      status: 200,
      body: null,
    });
    expect(store.currentFor(ALICE)).toBeNull();
    expect(session.has(SESSION_KEY)).toBe(false);
    expect(store.keyStateFor(ALICE)).toBeNull();
  });

  it("is not unlocked: there is no master password to enter", async () => {
    const store = createDataKeyStore(connectorStoring(null).fetcher);

    expect(await store.unlock(ALICE, "hunter22", false)).toEqual({
      ok: false,
      failure: { kind: "NOT_SET" },
    });
  });
});

describe("unlocking an account", () => {
  it("holds the key the master password unwraps, as the key of the stored bundle", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");

    expect(await store.unlock(ALICE, "hunter22", false)).toEqual({ ok: true });

    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
    expect(store.keyStateFor(ALICE)).toBe("PROTECTED");
    expect(JSON.parse(session.get(SESSION_KEY) ?? "{}")).toEqual({
      user_id: ALICE,
      dek: bytesToBase64(dek),
      wrapped_dek: storedBundle(connector).wrapped_dek,
    });
  });

  it("holds nothing after a wrong password", async () => {
    const { store } = await storeWithPassword(generateDek(), "hunter22");

    expect(await store.unlock(ALICE, "not the password", false)).toEqual({
      ok: false,
      failure: { kind: "WRONG_PASSWORD" },
    });

    expect(store.currentFor(ALICE)).toBeNull();
  });

  it("reads an empty password as a wrong one", async () => {
    const { store } = await storeWithPassword(generateDek(), "hunter22");

    expect(await store.unlock(ALICE, "", false)).toEqual({
      ok: false,
      failure: { kind: "WRONG_PASSWORD" },
    });
  });

  it.each([
    ["a wrapped key too short to be one", { wrapped_dek: "AAAA" }],
    ["a wrapped key that is not base64", { wrapped_dek: "not base64!" }],
    ["a salt that is not base64", { kdf_salt: "not base64!" }],
  ])(
    "says that a stored key no password can unwrap is damaged: %s",
    async (_name, damage) => {
      const bundle = await bundleOf(generateDek(), "hunter22");
      const store = createDataKeyStore(
        connectorStoring({ ...bundle, ...damage }).fetcher,
      );

      expect(await store.unlock(ALICE, "hunter22", false)).toEqual({
        ok: false,
        failure: { kind: "DAMAGED_KEY_BUNDLE" },
      });
    },
  );

  it("reports a connector that did not answer the key as a failed request, and not as a missing password", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );
    connector.answerNext(GET_BUNDLE, 502, { detail: "unwell" });

    const result = await store.unlock(ALICE, "hunter22", false);

    expect(result).toMatchObject({
      ok: false,
      failure: { kind: "REQUEST_FAILED", outcome: { status: 502 } },
    });
  });

  it("gives two tabs that unlock at once the same key", async () => {
    const dek = generateDek();
    const { connector } = await storeWithPassword(dek, "hunter22");
    const firstTab = createDataKeyStore(connector.fetcher);
    const secondTab = createDataKeyStore(connector.fetcher);

    const results = await Promise.all([
      firstTab.unlock(ALICE, "hunter22", false),
      secondTab.unlock(ALICE, "hunter22", true),
    ]);

    expect(results).toEqual([{ ok: true }, { ok: true }]);
    expect(b64(firstTab.currentFor(ALICE))).toBe(bytesToBase64(dek));
    expect(b64(secondTab.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });

  it("stores a bundle that carries no check value again with the value added, and changes nothing else of it", async () => {
    const dek = generateDek();
    const before = await bundleOf(dek, "hunter22", {
      keyEpoch: 4,
      hasKeyCheck: false,
    });
    const connector = connectorStoring(before);
    const store = createDataKeyStore(connector.fetcher);

    expect(await store.unlock(ALICE, "hunter22", false)).toEqual({ ok: true });

    expect(storedBundle(connector)).toEqual({
      ...before,
      key_check: connectorKeyCheckOf(dek),
    });
    expect(
      connector.sent.filter((request) => request.method === "PUT"),
    ).toMatchObject([
      {
        path: `/sync/bundle?if_wrapped_dek=${encodeURIComponent(before.wrapped_dek)}`,
      },
    ]);
  });

  it("writes nothing to a bundle that already carries its check value", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );

    await store.unlock(ALICE, "hunter22", false);

    expect(connector.lines()).toEqual([GET_BUNDLE]);
  });

  it("adds no check value to a bundle another client replaced meanwhile, and stays unlocked with the key it unwrapped", async () => {
    const dek = generateDek();
    const connector = connectorStoring(
      await bundleOf(dek, "hunter22", { hasKeyCheck: false }),
    );
    const replacement = await bundleOf(generateDek(), "elsewhere");
    const store = createDataKeyStore(
      withAnotherClient(connector, "PUT /sync/bundle", () => {
        connector.keyBundle = { ...replacement };
      }),
    );

    expect(await store.unlock(ALICE, "hunter22", false)).toEqual({ ok: true });

    expect(storedBundle(connector)).toEqual(replacement);
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });
});

describe("setting a first master password", () => {
  it(
    "stores a new random key wrapped under the password, with its check value, in one rekey, and holds it",
    async () => {
      const connector = connectorStoring(null);
      const store = createDataKeyStore(connector.fetcher);
      await store.loadForAccount(ALICE);

      expect(await store.setPassword(ALICE, "first-password")).toEqual({
        ok: true,
      });

      const stored = storedBundle(connector);
      const recovered = await unwrapBundle(stored, "first-password");
      expect(bytesToBase64(recovered)).not.toBe(DEFAULT_KEY_B64);
      expect(stored.key_epoch).toBe(1);
      expect(stored.key_check).toBe(connectorKeyCheckOf(recovered));
      // The rekey names the key its blobs are sealed under: the bundle's.
      expect(rekeysSent(connector).map(namedKeyOf)).toEqual([stored.key_check]);
      expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(recovered));
      expect(store.keyStateFor(ALICE)).toBe("PROTECTED");
      expect(count(connector, POST_REKEY)).toBe(1);
      expect(count(connector, "PUT /sync/bundle")).toBe(0);
      expect(await rememberedEntries()).toEqual({});
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "seals what the account held under its default key again under the new key, at the next revision",
    async () => {
      const connector = connectorStoring(null);
      const id = await addImbueCloudRecord(connector, OWNER_DEFAULT_KEY, {
        ssh_private_key: "k",
      });
      const revisionBefore = connector.records.get(id)?.["revision"] as number;
      const store = createDataKeyStore(connector.fetcher);

      await store.setPassword(ALICE, "first-password");

      const newKey = store.currentFor(ALICE) ?? new Uint8Array();
      expect(await secretsOf(connector, id, newKey)).toEqual({
        ssh_private_key: "k",
      });
      expect(connector.records.get(id)?.["revision"]).toBe(revisionBefore + 1);
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "leaves as stored what no client seals under the default key, which only the connector could have made",
    async () => {
      const connector = connectorStoring(null);
      const cloudId = await addImbueCloudRecord(connector, OWNER_DEFAULT_KEY, {
        ssh_private_key: "k",
      });
      const localId = await addLocalRecord(connector, OWNER_DEFAULT_KEY);
      // The record's own field names Imbue Cloud, and the part says it was
      // sealed for a workspace on Docker.
      const relabelledId = await addImbueCloudRecord(
        connector,
        OWNER_DEFAULT_KEY,
        recordPartSealedFor({ restic_env: "x" }, ALICE, null, "docker"),
      );
      const payload = await encryptRecordSecrets(OWNER_DEFAULT_KEY, {
        token: "t",
      });
      connector.documents.set("connection/conn-1", {
        revision: 2,
        encrypted_payload: payload,
      });
      const leftAsStored = [localId, relabelledId].map((id) => ({
        id,
        record: { ...connector.records.get(id) },
      }));
      const store = createDataKeyStore(connector.fetcher);

      expect(await store.setPassword(ALICE, "first-password")).toEqual({
        ok: true,
      });

      const newKey = store.currentFor(ALICE) ?? new Uint8Array();
      expect(await secretsOf(connector, cloudId, newKey)).toEqual({
        ssh_private_key: "k",
      });
      for (const { id, record } of leftAsStored) {
        expect(connector.records.get(id)).toEqual(record);
        await expect(secretsOf(connector, id, newKey)).rejects.toThrow(
          UnreadableRecordSecretsError,
        );
      }
      expect(connector.documents.get("connection/conn-1")).toEqual({
        revision: 2,
        encrypted_payload: payload,
      });
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "set again in a tab that kept the key of the one the connector no longer stores, keeps what that key opens",
    async () => {
      const keyBefore = generateDek();
      const { store, connector } = await storeWithPassword(
        keyBefore,
        "hunter22",
      );
      const underTheKeyBefore = await addLocalRecord(connector, keyBefore);
      const underTheDefaultKey = await addImbueCloudRecord(
        connector,
        OWNER_DEFAULT_KEY,
        { ssh_private_key: "k" },
      );
      await store.unlock(ALICE, "hunter22", false);
      connector.keyBundle = null;
      await store.loadForAccount(ALICE);

      expect(await store.setPassword(ALICE, "second-password")).toEqual({
        ok: true,
      });

      const newKey = store.currentFor(ALICE) ?? new Uint8Array();
      expect(bytesToBase64(newKey)).not.toBe(bytesToBase64(keyBefore));
      expect(await secretsOf(connector, underTheKeyBefore, newKey)).toEqual({
        restic_env: "x",
      });
      expect(await secretsOf(connector, underTheDefaultKey, newKey)).toEqual({
        ssh_private_key: "k",
      });
      expect(store.heldKeyFor(ALICE)).toMatchObject({ keyState: "PROTECTED" });
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "opens the parts with the default key the connector answers then, and not one the tab read earlier",
    async () => {
      const connector = connectorStoring(null);
      const id = await addImbueCloudRecord(connector, OWNER_DEFAULT_KEY, {
        ssh_private_key: "k",
      });
      const store = createDataKeyStore(connector.fetcher);
      expect(await loadedKey(store, ALICE)).toBe(DEFAULT_KEY_B64);
      // The connector's secret is replaced and its sweep run under the open
      // tab.
      connector.rotateDefaultKey(ROTATED_DEFAULT_KEY);
      connector.sweepDefaultKeyRotation();

      expect(await store.setPassword(ALICE, "first-password")).toEqual({
        ok: true,
      });

      // The part is under the new key, and not left under the default key
      // for want of a key that opens it.
      const newKey = await unwrapBundle(
        storedBundle(connector),
        "first-password",
      );
      expect(await secretsOf(connector, id, newKey)).toEqual({
        ssh_private_key: "k",
      });
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "opens the parts with the default key read again when a rotation swept them under a request it had built",
    async () => {
      const connector = connectorStoring(null);
      const ids = [
        await addImbueCloudRecord(connector, OWNER_DEFAULT_KEY, {
          ssh_private_key: "k",
        }),
        await addImbueCloudRecord(connector, OWNER_DEFAULT_KEY, {
          ssh_private_key: "k",
        }),
      ];
      // The connector's secret is replaced and its sweep run between the
      // set's first listing and its request, which the raised revisions
      // refuse.
      const store = createDataKeyStore(
        withAnotherClient(connector, POST_REKEY, () => {
          connector.rotateDefaultKey(ROTATED_DEFAULT_KEY);
          connector.sweepDefaultKeyRotation();
        }),
      );

      expect(await store.setPassword(ALICE, "first-password")).toEqual({
        ok: true,
      });

      // Every part is under the new key, and none is left under a default
      // key for want of a key that opens it.
      const newKey = await unwrapBundle(
        storedBundle(connector),
        "first-password",
      );
      for (const id of ids)
        expect(await secretsOf(connector, id, newKey)).toEqual({
          ssh_private_key: "k",
        });
      expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(newKey));
      expect(count(connector, POST_REKEY)).toBe(2);
      expect(count(connector, GET_DEFAULT_KEY)).toBe(2);
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it("refuses a password shorter than a new one may be, and asks the connector nothing", async () => {
    const connector = connectorStoring(null);
    const store = createDataKeyStore(connector.fetcher);

    expect(await store.setPassword(ALICE, "hunter2")).toEqual({
      ok: false,
      failure: { kind: "PASSWORD_TOO_SHORT" },
    });
    expect(connector.lines()).toEqual([]);
  });

  it("is refused for an account that has one, and drops the default key the tab still held", async () => {
    const connector = connectorStoring(null);
    const store = createDataKeyStore(connector.fetcher);
    await store.loadForAccount(ALICE);
    const elsewhere = await bundleOf(generateDek(), "elsewhere");
    connector.keyBundle = { ...elsewhere };

    expect(await store.setPassword(ALICE, "first-password")).toEqual({
      ok: false,
      failure: { kind: "ALREADY_SET" },
    });

    expect(storedBundle(connector)).toEqual(elsewhere);
    expect(store.currentFor(ALICE)).toBeNull();
    expect(count(connector, POST_REKEY)).toBe(0);
  });

  it(
    "leaves exactly one recoverable key when two tabs set it at once, and the loser holds none",
    async () => {
      const connector = connectorStoring(null);
      const firstTab = createDataKeyStore(connector.fetcher);
      const secondTab = createDataKeyStore(connector.fetcher, {
        session: {
          getItem: () => null,
          setItem: () => undefined,
          removeItem: () => undefined,
        },
      });

      const results = await Promise.all([
        firstTab.setPassword(ALICE, "first-tab-password"),
        secondTab.setPassword(ALICE, "second-tab-password"),
      ]);

      expect(results.filter((result) => !result.ok)).toEqual([
        { ok: false, failure: { kind: "ALREADY_SET" } },
      ]);
      const [winner, winnerPassword, loser] = results[0].ok
        ? [firstTab, "first-tab-password", secondTab]
        : [secondTab, "second-tab-password", firstTab];
      const recovered = await unwrapBundle(
        storedBundle(connector),
        winnerPassword,
      );
      expect(b64(winner.currentFor(ALICE))).toBe(bytesToBase64(recovered));
      expect(loser.currentFor(ALICE)).toBeNull();
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "builds the rekey again from a fresh listing when a record moved meanwhile",
    async () => {
      const connector = connectorStoring(null);
      const id = await addImbueCloudRecord(connector, OWNER_DEFAULT_KEY, {
        ssh_private_key: "k",
      });
      const store = createDataKeyStore(
        withAnotherClient(connector, POST_REKEY, () =>
          connector.writeRecord(id, { display_name: "renamed" }),
        ),
      );

      expect(await store.setPassword(ALICE, "first-password")).toEqual({
        ok: true,
      });

      expect(count(connector, GET_SEALED_BLOBS)).toBe(2);
      expect(count(connector, POST_REKEY)).toBe(2);
      expect(
        await secretsOf(
          connector,
          id,
          store.currentFor(ALICE) ?? new Uint8Array(),
        ),
      ).toEqual({ ssh_private_key: "k" });
      expect(connector.records.get(id)?.["display_name"]).toBe("renamed");
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "gives up when the account's records are still moving after every rebuilt rekey, with nothing changed",
    async () => {
      const connector = connectorStoring(null);
      const id = await addImbueCloudRecord(connector, OWNER_DEFAULT_KEY, {
        ssh_private_key: "k",
      });
      const store = createDataKeyStore(
        withAnotherClient(
          connector,
          POST_REKEY,
          () => connector.writeRecord(id, {}),
          REKEY_REBUILD_LIMIT + 1,
        ),
      );
      await store.loadForAccount(ALICE);

      expect(await store.setPassword(ALICE, "first-password")).toEqual({
        ok: false,
        failure: { kind: "BLOBS_KEPT_CHANGING" },
      });

      expect(count(connector, POST_REKEY)).toBe(REKEY_REBUILD_LIMIT + 1);
      expect(connector.keyBundle).toBeNull();
      expect(await secretsOf(connector, id, OWNER_DEFAULT_KEY)).toEqual({
        ssh_private_key: "k",
      });
      expect(b64(store.currentFor(ALICE))).toBe(DEFAULT_KEY_B64);
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "says that the default key is unavailable where the connector cannot answer it",
    async () => {
      const connector = connectorStoring(null);
      connector.defaultKey = null;
      const store = createDataKeyStore(connector.fetcher);

      expect(await store.setPassword(ALICE, "first-password")).toEqual({
        ok: false,
        failure: { kind: "DEFAULT_KEY_UNAVAILABLE" },
      });
      expect(connector.keyBundle).toBeNull();
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "holds and remembers no new key when the connector does not take the rekey",
    async () => {
      const connector = connectorStoring(null);
      const store = createDataKeyStore(connector.fetcher);
      await store.loadForAccount(ALICE);
      connector.answerNext(POST_REKEY, 502, { detail: "unwell" });

      expect(await store.setPassword(ALICE, "first-password")).toMatchObject({
        ok: false,
        failure: { kind: "REQUEST_FAILED", outcome: { status: 502 } },
      });

      expect(b64(store.currentFor(ALICE))).toBe(DEFAULT_KEY_B64);
      expect(await rememberedEntries()).toEqual({});
      expect(connector.keyBundle).toBeNull();
    },
    SEVERAL_DERIVATIONS_MS,
  );
});

describe("changing the master password from an unlocked tab", () => {
  it(
    "wraps the key the tab holds under the new password, at the same epoch and with the same check value, with no need of the old one",
    async () => {
      const dek = generateDek();
      const before = await bundleOf(dek, "old-password", { keyEpoch: 4 });
      const connector = connectorStoring(before);
      const id = await addImbueCloudRecord(connector, dek, { a: 1 });
      const recordBefore = { ...connector.records.get(id) };
      const store = createDataKeyStore(connector.fetcher);
      await store.unlock(ALICE, "old-password", false);

      expect(await store.changePassword(ALICE, "new-password")).toEqual({
        ok: true,
      });

      const stored = storedBundle(connector);
      expect(stored.key_epoch).toBe(4);
      expect(stored.key_check).toBe(before.key_check);
      expect(stored.wrapped_dek).not.toBe(before.wrapped_dek);
      expect(b64(await unwrapBundle(stored, "new-password"))).toBe(
        bytesToBase64(dek),
      );
      await expect(unwrapBundle(stored, "old-password")).rejects.toThrow();
      expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
      expect(
        connector.sent.filter((request) => request.method === "PUT"),
      ).toMatchObject([
        {
          path: `/sync/bundle?if_wrapped_dek=${encodeURIComponent(before.wrapped_dek)}`,
        },
      ]);
      expect(connector.records.get(id)).toEqual(recordBefore);
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it("refuses a password shorter than a new one may be", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "old-password",
    );
    await store.unlock(ALICE, "old-password", false);
    const before = storedBundle(connector);

    expect(await store.changePassword(ALICE, "short")).toEqual({
      ok: false,
      failure: { kind: "PASSWORD_TOO_SHORT" },
    });
    expect(storedBundle(connector)).toEqual(before);
  });

  it("changes nothing from a tab that holds no key, or holds another account's", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "old-password",
    );
    const before = storedBundle(connector);

    expect(await store.changePassword(ALICE, "new-password")).toEqual({
      ok: false,
      failure: { kind: "LOCKED" },
    });
    await store.unlock(BOB, "old-password", false);
    expect(await store.changePassword(ALICE, "new-password")).toEqual({
      ok: false,
      failure: { kind: "LOCKED" },
    });

    expect(storedBundle(connector)).toEqual(before);
  });

  it("says that an account with no master password has none to change", async () => {
    const store = createDataKeyStore(connectorStoring(null).fetcher);
    await store.loadForAccount(ALICE);

    expect(await store.changePassword(ALICE, "new-password")).toEqual({
      ok: false,
      failure: { kind: "NOT_SET" },
    });
    expect(b64(store.currentFor(ALICE))).toBe(DEFAULT_KEY_B64);
  });

  it(
    "leaves the tab and the device holding the key under the new bundle, so a reload opens with it",
    async () => {
      const dek = generateDek();
      const { store, connector } = await storeWithPassword(dek, "old-password");
      await store.unlock(ALICE, "old-password", true);

      await store.changePassword(ALICE, "new-password");

      const afterReload = createDataKeyStore(connector.fetcher);
      expect(await loadedKey(afterReload, ALICE)).toBe(bytesToBase64(dek));
      session.clear();
      const newTab = createDataKeyStore(connector.fetcher);
      expect(await loadedKey(newTab, ALICE)).toBe(bytesToBase64(dek));
      expect(await rememberedEntries()).toEqual({
        [`dek:${ALICE}`]: bytesToBase64(dek),
        [`dek-bundle:${ALICE}`]: storedBundle(connector).wrapped_dek,
      });
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it("refuses to wrap a key the account no longer uses, leaves the stored bundle and drops the key", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "old-password",
    );
    await store.unlock(ALICE, "old-password", false);
    // The master password was set anew elsewhere, which made a new data key.
    const current = await bundleOf(generateDek(), "elsewhere");
    connector.keyBundle = { ...current };

    expect(await store.changePassword(ALICE, "new-password")).toEqual({
      ok: false,
      failure: { kind: "KEY_NOT_CURRENT" },
    });

    expect(storedBundle(connector)).toEqual(current);
    expect(store.currentFor(ALICE)).toBeNull();
  });

  it(
    "is refused when another client replaced the bundle between the read and the write, and keeps a key that is still the account's",
    async () => {
      const dek = generateDek();
      const connector = connectorStoring(await bundleOf(dek, "old-password"));
      // Another client changed the password at the same moment: the same
      // key, wrapped anew.
      const changedElsewhere = await bundleOf(dek, "elsewhere");
      const store = createDataKeyStore(
        withAnotherClient(connector, "PUT /sync/bundle", () => {
          connector.keyBundle = { ...changedElsewhere };
        }),
      );
      await store.unlock(ALICE, "old-password", false);

      expect(await store.changePassword(ALICE, "new-password")).toEqual({
        ok: false,
        failure: { kind: "KEY_NOT_CURRENT" },
      });

      expect(storedBundle(connector)).toEqual(changedElsewhere);
      expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "reports a connector that did not take the new bundle, and leaves the stored one",
    async () => {
      const { store, connector } = await storeWithPassword(
        generateDek(),
        "old-password",
      );
      await store.unlock(ALICE, "old-password", false);
      const before = storedBundle(connector);
      connector.answerNext(
        `PUT /sync/bundle?if_wrapped_dek=${encodeURIComponent(before.wrapped_dek)}`,
        503,
        { detail: "unwell" },
      );

      expect(await store.changePassword(ALICE, "new-password")).toMatchObject({
        ok: false,
        failure: { kind: "REQUEST_FAILED", outcome: { status: 503 } },
      });
      expect(storedBundle(connector)).toEqual(before);
    },
    SEVERAL_DERIVATIONS_MS,
  );
});

describe("a master password changed on another device", () => {
  it("leaves a tab that holds the key holding it, with no password asked", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "old-password");
    await store.unlock(ALICE, "old-password", false);
    const changed = await bundleOf(dek, "new-password");
    connector.keyBundle = { ...changed };

    expect(await store.sealingKeyFor(ALICE)).toMatchObject({
      ok: true,
      body: { keyState: "PROTECTED", keyCheck: connectorKeyCheckOf(dek) },
    });

    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
    expect(JSON.parse(session.get(SESSION_KEY) ?? "{}")).toMatchObject({
      wrapped_dek: changed.wrapped_dek,
    });
  });

  it("opens a new tab of a browser that remembers the key with no password asked, and has the device name the new bundle", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "old-password");
    await store.unlock(ALICE, "old-password", true);
    const changed = await bundleOf(dek, "new-password");
    connector.keyBundle = { ...changed };

    session.clear();
    const newTab = createDataKeyStore(connector.fetcher);

    expect(await loadedKey(newTab, ALICE)).toBe(bytesToBase64(dek));
    expect(await rememberedEntries()).toEqual({
      [`dek:${ALICE}`]: bytesToBase64(dek),
      [`dek-bundle:${ALICE}`]: changed.wrapped_dek,
    });
  });

  it("asks a tab that holds the key for the new password once when a desktop from before the check value changed it", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "old-password");
    await store.unlock(ALICE, "old-password", true);
    connector.keyBundle = {
      ...(await bundleOf(dek, "new-password", { hasKeyCheck: false })),
    };

    expect(await loadedKey(store, ALICE)).toBeNull();
    expect(store.currentFor(ALICE)).toBeNull();

    expect(await store.unlock(ALICE, "new-password", true)).toEqual({
      ok: true,
    });
    expect(storedBundle(connector).key_check).toBe(connectorKeyCheckOf(dek));
  });

  it("keeps the key of a bundle that carries no check value for as long as it is the stored one", async () => {
    const dek = generateDek();
    const connector = connectorStoring(
      await bundleOf(dek, "old-password", { hasKeyCheck: false }),
    );
    // The connector does not take the check value the unlock would add.
    const store = createDataKeyStore((path, init) =>
      init?.method === "PUT"
        ? Promise.resolve(new Response("{}", { status: 503 }))
        : connector.fetcher(path, init),
    );
    await store.unlock(ALICE, "old-password", false);

    expect(await loadedKey(store, ALICE)).toBe(bytesToBase64(dek));
    expect(storedBundle(connector).key_check).toBeUndefined();
  });
});

describe("removing the master password", () => {
  it("seals what the account holds under its default key again, leaves it with no bundle, and holds the default key", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");
    const id = await addImbueCloudRecord(connector, dek, {
      ssh_private_key: "k",
    });
    await store.unlock(ALICE, "hunter22", true);

    expect(await store.removePassword(ALICE)).toEqual({ ok: true });

    expect(connector.keyBundle).toBeNull();
    expect(await secretsOf(connector, id, OWNER_DEFAULT_KEY)).toEqual({
      ssh_private_key: "k",
    });
    expect(count(connector, POST_REKEY)).toBe(1);
    expect(b64(store.currentFor(ALICE))).toBe(DEFAULT_KEY_B64);
    expect(store.keyStateFor(ALICE)).toBe("DEFAULT");
    expect(await rememberedEntries()).toEqual({});
  });

  it("is refused, naming what stands in the way, while the account holds what only a master password may protect, and sends no rekey", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");
    await addImbueCloudRecord(connector, dek, { ssh_private_key: "k" });
    const localId = await addLocalRecord(connector, dek);
    connector.documents.set("connection/conn-1", {
      revision: 2,
      encrypted_payload: await encryptRecordSecrets(dek, { token: "t" }),
    });
    await store.unlock(ALICE, "hunter22", false);
    const before = storedBundle(connector);

    expect(await store.removePassword(ALICE)).toEqual({
      ok: false,
      failure: {
        kind: "REMOVAL_BLOCKED",
        blockers: {
          workspaceIds: [localId],
          documents: [{ kind: "connection", docId: "conn-1" }],
        },
      },
    });

    expect(count(connector, POST_REKEY)).toBe(0);
    expect(storedBundle(connector)).toEqual(before);
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });

  it("names what the connector says stands in the way when it refuses the rekey itself", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", false);
    connector.answerNext(POST_REKEY, 409, {
      detail: {
        code: "master_password_required",
        message: "The master password protects these.",
        records: [{ workspace_id: "agent-local-9" }],
        documents: [{ kind: "connection", doc_id: "conn-9" }],
      },
    });

    expect(await store.removePassword(ALICE)).toEqual({
      ok: false,
      failure: {
        kind: "REMOVAL_BLOCKED",
        blockers: {
          workspaceIds: ["agent-local-9"],
          documents: [{ kind: "connection", docId: "conn-9" }],
        },
      },
    });
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });

  it("is refused from a tab that holds no key, and for an account that has no master password", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );

    expect(await store.removePassword(ALICE)).toEqual({
      ok: false,
      failure: { kind: "LOCKED" },
    });
    connector.keyBundle = null;
    expect(await store.removePassword(ALICE)).toEqual({
      ok: false,
      failure: { kind: "NOT_SET" },
    });
  });

  it("is refused from a tab whose key is no longer the account's, which drops it", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );
    await store.unlock(ALICE, "hunter22", false);
    const current = await bundleOf(generateDek(), "elsewhere");
    connector.keyBundle = { ...current };

    expect(await store.removePassword(ALICE)).toEqual({
      ok: false,
      failure: { kind: "KEY_NOT_CURRENT" },
    });

    expect(storedBundle(connector)).toEqual(current);
    expect(store.currentFor(ALICE)).toBeNull();
  });

  it("says that the default key is unavailable where the connector cannot answer it, and changes nothing", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", false);
    connector.defaultKey = null;

    expect(await store.removePassword(ALICE)).toEqual({
      ok: false,
      failure: { kind: "DEFAULT_KEY_UNAVAILABLE" },
    });
    expect(connector.keyBundle).not.toBeNull();
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });

  it("seals under the default key the connector answers then, and not one the tab read earlier", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");
    const id = await addImbueCloudRecord(connector, dek, {
      ssh_private_key: "k",
    });
    await store.unlock(ALICE, "hunter22", false);
    connector.rotateDefaultKey(ROTATED_DEFAULT_KEY);

    expect(await store.removePassword(ALICE)).toEqual({ ok: true });

    expect(await secretsOf(connector, id, ROTATED_DEFAULT_KEY)).toEqual({
      ssh_private_key: "k",
    });
    expect(b64(store.currentFor(ALICE))).toBe(
      bytesToBase64(ROTATED_DEFAULT_KEY),
    );
    expect(rekeysSent(connector).map(namedKeyOf)).toEqual([
      connectorKeyCheckOf(ROTATED_DEFAULT_KEY),
    ]);
  });

  it("reads the default key again and builds the removal again when the connector refuses it for a default key that was just replaced", async () => {
    const dek = generateDek();
    const connector = connectorStoring(await bundleOf(dek, "hunter22"));
    const id = await addImbueCloudRecord(connector, dek, {
      ssh_private_key: "k",
    });
    // The secret is replaced between the removal's read of the default key
    // and its request.
    const store = createDataKeyStore(
      withAnotherClient(connector, GET_SEALED_BLOBS, () =>
        connector.rotateDefaultKey(ROTATED_DEFAULT_KEY),
      ),
    );
    await store.unlock(ALICE, "hunter22", false);

    expect(await store.removePassword(ALICE)).toEqual({ ok: true });

    expect(rekeysSent(connector).map(namedKeyOf)).toEqual([
      connectorKeyCheckOf(OWNER_DEFAULT_KEY),
      connectorKeyCheckOf(ROTATED_DEFAULT_KEY),
    ]);
    expect(count(connector, GET_DEFAULT_KEY)).toBe(2);
    expect(connector.keyBundle).toBeNull();
    expect(await secretsOf(connector, id, ROTATED_DEFAULT_KEY)).toEqual({
      ssh_private_key: "k",
    });
    expect(b64(store.currentFor(ALICE))).toBe(
      bytesToBase64(ROTATED_DEFAULT_KEY),
    );
    expect(store.keyStateFor(ALICE)).toBe("DEFAULT");
  });

  it("gives up on a removal whose default key is replaced under every request, and changes nothing", async () => {
    const dek = generateDek();
    const connector = connectorStoring(await bundleOf(dek, "hunter22"));
    const id = await addImbueCloudRecord(connector, dek, {
      ssh_private_key: "k",
    });
    const before = storedBundle(connector);
    let rotationCount = 0;
    // Each request is built for a default key and a listing the account has
    // left by the time it arrives. The connector judges the key before the
    // listing, so the key is what the removal is told of.
    const store = createDataKeyStore(
      withAnotherClient(
        connector,
        GET_SEALED_BLOBS,
        () => {
          rotationCount += 1;
          connector.rotateDefaultKey(new Uint8Array(32).fill(rotationCount));
          const record = connector.records.get(id);
          if (record !== undefined)
            record["revision"] = (record["revision"] as number) + 1;
        },
        REKEY_REBUILD_LIMIT + 1,
      ),
    );
    await store.unlock(ALICE, "hunter22", false);

    expect(await store.removePassword(ALICE)).toEqual({
      ok: false,
      failure: { kind: "DEFAULT_KEY_KEPT_CHANGING" },
    });

    expect(count(connector, POST_REKEY)).toBe(REKEY_REBUILD_LIMIT + 1);
    expect(storedBundle(connector)).toEqual(before);
    expect(await secretsOf(connector, id, dek)).toEqual({
      ssh_private_key: "k",
    });
    // The key the tab holds is still the account's.
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });
});

describe("what the browser holds for each account", () => {
  it("remembers the key under the account that unlocked, and under nothing else", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");

    await store.unlock(ALICE, "hunter22", true);

    expect(await rememberedEntries()).toEqual({
      [`dek:${ALICE}`]: bytesToBase64(dek),
      [`dek-bundle:${ALICE}`]: storedBundle(connector).wrapped_dek,
    });
  });

  it("remembers nothing for an account that unlocks without asking, and drops what it remembered before", async () => {
    const dek = generateDek();
    const { store } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", true);

    await store.unlock(ALICE, "hunter22", false);

    expect(await rememberedEntries()).toEqual({});
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });

  it("never hands one account's key to another, from the tab or from the device", async () => {
    const dek = generateDek();
    const { store } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", true);

    // Bob signs in while Alice's key is held by the tab and remembered.
    expect(await loadedKey(store, BOB)).toBeNull();
    expect(store.currentFor(ALICE)).toBeNull();
    // Alice's remembered key is still there for her next sign-in.
    expect(await loadedKey(store, ALICE)).toBe(bytesToBase64(dek));
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });

  it("answers no key to an account other than the one the tab was unlocked for", async () => {
    const dek = generateDek();
    const { store } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", false);

    expect(store.currentFor(BOB)).toBeNull();
    expect(store.currentFor("")).toBeNull();
    expect(store.keyStateFor(BOB)).toBeNull();
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });

  it("keeps the key the device remembers when a new tab finds no master password stored, until that is confirmed", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );
    await store.unlock(ALICE, "hunter22", true);
    const rememberedBefore = await rememberedEntries();
    connector.keyBundle = null;
    session.clear();

    const inNewTab = createDataKeyStore(connector.fetcher);

    expect(await loadedKey(inNewTab, ALICE)).toBeNull();
    expect(await rememberedEntries()).toEqual(rememberedBefore);

    expect(await inNewTab.confirmRemoval(ALICE)).toEqual({ ok: true });

    expect(await loadedKey(inNewTab, ALICE)).toBe(DEFAULT_KEY_B64);
    expect(await rememberedEntries()).toEqual({});
  });

  it("takes a key the device remembers as knowing the master password, where the browser holds no note of it", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );
    await store.unlock(ALICE, "hunter22", true);
    const rememberedBefore = await rememberedEntries();
    connector.keyBundle = null;
    session.clear();
    seenNotes.clear();

    const inNewTab = createDataKeyStore(connector.fetcher);

    expect(await inNewTab.loadForAccount(ALICE)).toMatchObject({
      ok: true,
      body: { keyState: "REMOVED_ELSEWHERE", key: null },
    });
    expect(await rememberedEntries()).toEqual(rememberedBefore);
    expect(count(connector, GET_DEFAULT_KEY)).toBe(0);

    expect(await inNewTab.confirmRemoval(ALICE)).toEqual({ ok: true });

    expect(await loadedKey(inNewTab, ALICE)).toBe(DEFAULT_KEY_B64);
  });

  it("finds the tab's key again after a reload, for the account it was unlocked for", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", false);

    const afterReload = createDataKeyStore(connector.fetcher);

    expect(await loadedKey(afterReload, ALICE)).toBe(bytesToBase64(dek));
  });

  it("hands out no key of another bundle's, from the tab or from the device, and drops the tab's", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );
    await store.unlock(ALICE, "hunter22", true);
    // The master password was set anew elsewhere, which made a new data key.
    connector.keyBundle = { ...(await bundleOf(generateDek(), "elsewhere")) };

    const afterReload = createDataKeyStore(connector.fetcher);
    expect(await afterReload.loadForAccount(ALICE)).toMatchObject({
      ok: true,
      body: { keyState: "PROTECTED", key: null },
    });
    expect(afterReload.currentFor(ALICE)).toBeNull();
    expect(session.has(SESSION_KEY)).toBe(false);
    // The tab's copy is gone, and the remembered one is not handed out either.
    expect(await loadedKey(afterReload, ALICE)).toBeNull();
  });

  it(
    "keeps the key of a tab that changed the master password while a read of the bundle before it was under way",
    async () => {
      const dek = generateDek();
      const { connector } = await storeWithPassword(dek, "hunter22");
      const store = createDataKeyStore(connector.fetcher);
      await store.unlock(ALICE, "hunter22", false);

      const answerHeldRead = connector.holdNext(GET_BUNDLE);
      const loading = loadedKey(store, ALICE);
      expect(await store.changePassword(ALICE, "a-new-password")).toEqual({
        ok: true,
      });
      answerHeldRead();

      expect(await loading).toBe(bytesToBase64(dek));
      expect(JSON.parse(session.get(SESSION_KEY) ?? "{}")).toMatchObject({
        wrapped_dek: storedBundle(connector).wrapped_dek,
      });
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it(
    "keeps the key of a tab that set a master password while a read that found none was under way",
    async () => {
      const connector = connectorStoring(null);
      const store = createDataKeyStore(connector.fetcher);
      await store.loadForAccount(ALICE);

      const answerHeldRead = connector.holdNext(GET_BUNDLE);
      const sealing = store.sealingKeyFor(ALICE);
      expect(await store.setPassword(ALICE, "first-password")).toEqual({
        ok: true,
      });
      answerHeldRead();

      expect(await sealing).toMatchObject({
        ok: true,
        body: { keyState: "PROTECTED" },
      });
      const recovered = await unwrapBundle(
        storedBundle(connector),
        "first-password",
      );
      expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(recovered));
    },
    SEVERAL_DERIVATIONS_MS,
  );

  it("asks a tab that removed the master password for no confirmation when a read of the bundle before it was under way", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );
    await store.unlock(ALICE, "hunter22", false);

    const answerHeldRead = connector.holdNext(GET_BUNDLE);
    const sealing = store.sealingKeyFor(ALICE);
    expect(await store.removePassword(ALICE)).toEqual({ ok: true });
    answerHeldRead();

    expect(await sealing).toMatchObject({
      ok: true,
      body: { keyState: "DEFAULT" },
    });
    expect(await store.loadForAccount(ALICE)).toMatchObject({
      ok: true,
      body: { keyState: "DEFAULT" },
    });
  });

  it("opens again with the key of the current bundle once the account has unlocked with its new password", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );
    await store.unlock(ALICE, "hunter22", true);
    const currentDek = generateDek();
    connector.keyBundle = { ...(await bundleOf(currentDek, "elsewhere")) };
    const afterReload = createDataKeyStore(connector.fetcher);
    await afterReload.loadForAccount(ALICE);

    await afterReload.unlock(ALICE, "elsewhere", true);

    session.clear();
    const newTab = createDataKeyStore(connector.fetcher);
    expect(await loadedKey(newTab, ALICE)).toBe(bytesToBase64(currentDek));
  });

  it("hands out no kept key that names neither a bundle nor the default key, and drops the tab's", async () => {
    const dek = generateDek();
    const { store } = await storeWithPassword(dek, "hunter22");
    session.set(
      SESSION_KEY,
      JSON.stringify({ user_id: ALICE, dek: bytesToBase64(dek) }),
    );
    await (await openRememberedKeys()).put(`dek:${BOB}`, bytesToBase64(dek));

    expect(store.currentFor(ALICE)).toBeNull();
    expect(session.has(SESSION_KEY)).toBe(false);
    expect(await loadedKey(store, ALICE)).toBeNull();
    expect(await loadedKey(store, BOB)).toBeNull();
  });

  it("hands out no key from a kept entry that holds none, and drops the tab's", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );
    const wrappedDek = storedBundle(connector).wrapped_dek;
    session.set(
      SESSION_KEY,
      JSON.stringify({
        user_id: ALICE,
        dek: "not base64!",
        wrapped_dek: wrappedDek,
      }),
    );
    const remembered = await openRememberedKeys();
    await remembered.put(`dek:${BOB}`, "not base64!");
    await remembered.put(`dek-bundle:${BOB}`, wrappedDek);

    expect(store.currentFor(ALICE)).toBeNull();
    expect(session.has(SESSION_KEY)).toBe(false);
    expect(await loadedKey(store, ALICE)).toBeNull();
    expect(await loadedKey(store, BOB)).toBeNull();
  });

  it("reports a connector that did not answer the bundle, and keeps the key the tab holds", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", false);
    connector.answerNext(GET_BUNDLE, 502, { detail: "unwell" });

    expect(await store.loadForAccount(ALICE)).toMatchObject({
      ok: false,
      status: 502,
    });

    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });

  it("drops a tab's entry that names no account", async () => {
    session.set(SESSION_KEY, bytesToBase64(generateDek()));
    const connector = connectorStoring(await bundleOf(generateDek(), "pw"));
    const store = createDataKeyStore(connector.fetcher);

    expect(store.currentFor(ALICE)).toBeNull();
    expect(session.has(SESSION_KEY)).toBe(false);
    expect(await loadedKey(store, ALICE)).toBeNull();
  });

  it("forgets every account's remembered key and the tab's", async () => {
    const { store } = await storeWithPassword(generateDek(), "hunter22");
    await store.unlock(ALICE, "hunter22", true);
    await (await openRememberedKeys()).put(`dek:${BOB}`, "bobs-remembered-key");

    await store.forget();

    expect(await rememberedEntries()).toEqual({});
    expect(store.currentFor(ALICE)).toBeNull();
    expect(await loadedKey(store, ALICE)).toBeNull();
  });
});
