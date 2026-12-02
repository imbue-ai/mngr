// The store of remembered keys over a fake IndexedDB, in each state a
// browser's database can be in when this build first opens it.

import "fake-indexeddb/auto";
import { IDBFactory } from "fake-indexeddb";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { KeyValueStore } from "./rememberedKeys";

const DB_NAME = "minds-web";
const KEY_STORE = "dek";
// The stores the hosted web client before this one kept beside the keys.
const EARLIER_CLIENT_STORES = ["pending-creates", "profile-hashes"];

function awaitRequest<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function transactionDone(tx: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
}

/** Leave a database in the browser as an earlier client made it: at
 * `version`, with `storeNames`, and one entry in each store. */
async function seedDatabase(
  version: number,
  storeNames: readonly string[],
): Promise<void> {
  const request = indexedDB.open(DB_NAME, version);
  request.onupgradeneeded = () => {
    for (const name of storeNames) request.result.createObjectStore(name);
  };
  const db = await awaitRequest(request);
  const tx = db.transaction([...storeNames], "readwrite");
  for (const name of storeNames)
    tx.objectStore(name).put(`${name}-value`, `${name}-entry`);
  await transactionDone(tx);
  db.close();
}

interface DatabaseContents {
  version: number;
  /** Each store's entries, by the store's name. */
  stores: Record<string, Record<string, unknown>>;
}

/** What the browser's database holds now, read on a connection of its own
 * at whatever version the database has. */
async function readDatabase(): Promise<DatabaseContents> {
  const db = await awaitRequest(indexedDB.open(DB_NAME));
  try {
    const stores: Record<string, Record<string, unknown>> = {};
    for (const name of Array.from(db.objectStoreNames)) {
      const store = db.transaction(name, "readonly").objectStore(name);
      const keys = await awaitRequest(store.getAllKeys());
      const values = await awaitRequest(store.getAll());
      stores[name] = Object.fromEntries(
        keys.map((key, index) => [String(key), values[index]]),
      );
    }
    return { version: db.version, stores };
  } finally {
    db.close();
  }
}

/** The store as a page that has just loaded opens it: the module keeps its
 * connection for the page's life, so each test loads the module afresh. */
async function openInFreshPage(): Promise<KeyValueStore> {
  vi.resetModules();
  const { openRememberedKeys } = await import("./rememberedKeys");
  return openRememberedKeys();
}

beforeEach(() => {
  vi.stubGlobal("indexedDB", new IDBFactory());
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("opening the store of remembered keys", () => {
  it("makes a database that holds the keys and nothing else in a browser that has none", async () => {
    const store = await openInFreshPage();
    await store.put("dek:user-alice", "alice-key");

    expect(await readDatabase()).toEqual({
      version: 2,
      stores: { [KEY_STORE]: { "dek:user-alice": "alice-key" } },
    });
  });

  it("opens the database an earlier web client left, keeping its remembered key and leaving its other stores as they are", async () => {
    await seedDatabase(2, [KEY_STORE, ...EARLIER_CLIENT_STORES]);

    const store = await openInFreshPage();

    expect(await store.get("dek-entry")).toBe("dek-value");
    expect(await readDatabase()).toEqual({
      version: 2,
      stores: {
        [KEY_STORE]: { "dek-entry": "dek-value" },
        "pending-creates": { "pending-creates-entry": "pending-creates-value" },
        "profile-hashes": { "profile-hashes-entry": "profile-hashes-value" },
      },
    });
  });

  it("brings a database of the first version up without losing its key or adding a store nothing reads", async () => {
    await seedDatabase(1, [KEY_STORE, "pending-creates"]);

    const store = await openInFreshPage();

    expect(await store.get("dek-entry")).toBe("dek-value");
    const contents = await readDatabase();
    expect(contents.version).toBe(2);
    expect(Object.keys(contents.stores).sort()).toEqual([
      KEY_STORE,
      "pending-creates",
    ]);
  });

  it("opens a database another tab of this build already has open", async () => {
    const first = await openInFreshPage();
    await first.put("dek:user-alice", "alice-key");

    const second = await openInFreshPage();

    expect(await second.get("dek:user-alice")).toBe("alice-key");
  });
});

describe("the store of remembered keys", () => {
  it("keeps, lists, deletes and clears values by name", async () => {
    const store = await openInFreshPage();

    await store.put("dek:user-alice", "alice-key");
    await store.put("dek:user-bob", "bob-key");
    expect(await store.listKeys()).toEqual(["dek:user-alice", "dek:user-bob"]);

    await store.delete("dek:user-alice");
    expect(await store.get("dek:user-alice")).toBeUndefined();
    expect(await store.get("dek:user-bob")).toBe("bob-key");

    await store.clear();
    expect(await store.listKeys()).toEqual([]);
  });
});
