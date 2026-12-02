// Where a data key is kept when the user asks for it to be remembered on
// this device: one object store of this origin's IndexedDB.
//
// The accounts pages clear this store by name when the user signs out there
// (apps/remote_service_connector/frontend/src/webChromeKeys.ts), so the names
// here and there stay the same.
//
// A browser that ran the hosted web client before this one may hold two more
// stores in this database ("pending-creates" and "profile-hashes"), which
// nothing reads. They stay: deleting a store takes a new database version,
// and a tab still open on an earlier build blocks that upgrade and cannot
// open the database after it.

const DB_NAME = "minds-web";
const DB_VERSION = 2;
const KEY_STORE_NAME = "dek";

/** A store of small values under string keys. */
export interface KeyValueStore {
  get(key: string): Promise<unknown>;
  put(key: string, value: unknown): Promise<void>;
  delete(key: string): Promise<void>;
  clear(): Promise<void>;
  listKeys(): Promise<string[]>;
}

let dbPromise: Promise<IDBDatabase> | null = null;

function openDatabase(): Promise<IDBDatabase> {
  if (dbPromise !== null) return dbPromise;
  dbPromise = new Promise((resolve, reject) => {
    const request = indexedDB.open(DB_NAME, DB_VERSION);
    request.onupgradeneeded = () => {
      if (!request.result.objectStoreNames.contains(KEY_STORE_NAME)) {
        request.result.createObjectStore(KEY_STORE_NAME);
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  return dbPromise;
}

function awaitRequest<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

/** The store of remembered data keys in this browser. */
export async function openRememberedKeys(): Promise<KeyValueStore> {
  const db = await openDatabase();
  const store = (mode: IDBTransactionMode) =>
    db.transaction(KEY_STORE_NAME, mode).objectStore(KEY_STORE_NAME);
  return {
    get: (key) => awaitRequest<unknown>(store("readonly").get(key)),
    put: async (key, value) => {
      await awaitRequest(store("readwrite").put(value, key));
    },
    delete: async (key) => {
      await awaitRequest(store("readwrite").delete(key));
    },
    clear: async () => {
      await awaitRequest(store("readwrite").clear());
    },
    listKeys: async () => {
      const keys = await awaitRequest(store("readonly").getAllKeys());
      return keys.map((key) => String(key));
    },
  };
}
