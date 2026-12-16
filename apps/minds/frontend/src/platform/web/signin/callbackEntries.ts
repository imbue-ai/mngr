// How the callback of a sign-in that ran in the owner's own browser gets from
// the tab the provider redirected to the tab that waits for it: an entry of
// the origin's `localStorage`, under a key that holds the sign-in's `state`
// (specs/web-own-browser-sign-in/spec.md, sections 4.5 and 4.8).
//
// An entry holds an authorization code, or the provider's refusal. A code is
// of no use without the verifier latchkey keeps in the sandbox, and an entry
// nobody took is removed after twenty minutes.

const KEY_PREFIX = "minds.signInCallback.";
const MAX_AGE_MS = 20 * 60_000;

export type CallbackStorage = Pick<Storage, "getItem" | "setItem" | "removeItem" | "key" | "length">;

export interface SignInCallback {
  /** The callback's query, as the provider sent it. */
  readonly parameters: string;
  /** When the callback address was visited, in milliseconds since the epoch. */
  readonly receivedAt: number;
}

/** The origin's storage, or null in a browser that keeps none for it. */
export function browserCallbackStorage(): CallbackStorage | null {
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

export function signInCallbackKey(state: string): string {
  return `${KEY_PREFIX}${state}`;
}

export function stateOfCallback(parameters: string): string | null {
  const state = new URLSearchParams(parameters).get("state");
  return state === null || state === "" ? null : state;
}

function entryOf(text: string | null): SignInCallback | null {
  if (text === null) return null;
  let entry: unknown;
  try {
    entry = JSON.parse(text);
  } catch {
    return null;
  }
  if (entry === null || typeof entry !== "object") return null;
  const { parameters, receivedAt } = entry as Record<string, unknown>;
  return typeof parameters === "string" && typeof receivedAt === "number" ? { parameters, receivedAt } : null;
}

/** Leave a callback for the tab that waits on its `state`. Answers whether it
 * was kept: a browser may refuse the write. */
export function writeSignInCallback(storage: CallbackStorage, state: string, callback: SignInCallback): boolean {
  try {
    storage.setItem(signInCallbackKey(state), JSON.stringify(callback));
    return true;
  } catch {
    return false;
  }
}

export function readSignInCallback(storage: CallbackStorage, state: string): SignInCallback | null {
  try {
    return entryOf(storage.getItem(signInCallbackKey(state)));
  } catch {
    return null;
  }
}

export function removeSignInCallback(storage: CallbackStorage, state: string): void {
  try {
    storage.removeItem(signInCallbackKey(state));
  } catch {
    // An entry that could not be removed is removed with the old ones.
  }
}

/** Remove every entry that is older than twenty minutes, and every one that
 * cannot be read. */
export function removeOldSignInCallbacks(storage: CallbackStorage, now: number): void {
  try {
    const keys: string[] = [];
    for (let index = 0; index < storage.length; index += 1) {
      const key = storage.key(index);
      if (key !== null && key.startsWith(KEY_PREFIX)) keys.push(key);
    }
    for (const key of keys) {
      const entry = entryOf(storage.getItem(key));
      if (entry === null || now - entry.receivedAt > MAX_AGE_MS) storage.removeItem(key);
    }
  } catch {
    // A browser that refuses the storage keeps no entry to remove.
  }
}
