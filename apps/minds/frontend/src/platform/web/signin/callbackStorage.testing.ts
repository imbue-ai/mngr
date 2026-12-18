// A stand-in for the storage a browser keeps for one origin, for the tests of
// what a sign-in in the owner's own browser leaves there
// (`callbackEntries.ts`).
//
// Deliberately NOT named *.test.ts so vitest does not collect it.

/** A browser's storage for one origin, kept in memory. */
export function memoryOriginStorage(): Storage {
  const values = new Map<string, string>();
  return {
    get length() {
      return values.size;
    },
    key: (index) => [...values.keys()][index] ?? null,
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => {
      values.set(key, value);
    },
    removeItem: (key) => {
      values.delete(key);
    },
    clear: () => values.clear(),
  };
}

export function storageKeysOf(storage: Pick<Storage, "length" | "key">): string[] {
  const keys: string[] = [];
  for (let index = 0; index < storage.length; index += 1) {
    const key = storage.key(index);
    if (key !== null) keys.push(key);
  }
  return keys;
}
