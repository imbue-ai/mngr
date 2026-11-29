// The data key store over a fake of the connector's key bundle routes, a
// fake IndexedDB and a sessionStorage of the suite's own.

import "fake-indexeddb/auto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { jsonResponse, stubSessionStorage } from "../../../testing";
import type { Fetcher } from "../../result";
import { createDataKeyStore } from "./dataKey";
import type { DataKeyStore } from "./dataKey";
import { openRememberedKeys } from "./rememberedKeys";
import {
  bytesToBase64,
  generateDek,
  unwrapBundle,
  wrapDekToBundle,
} from "./secretbox";
import type { KeyBundle } from "./secretbox";

const ALICE = "user-alice";
const BOB = "user-bob";
const SESSION_KEY = "minds-web-dek";

interface FakeConnector {
  fetcher: Fetcher;
  bundle(): KeyBundle | null;
  /** Store another bundle, as another device does. */
  replaceBundle(next: KeyBundle | null): void;
  /** Answer every request from now on with this status. */
  failWith(status: number): void;
}

/** The connector's key bundle routes, with the rule that a bundle put only
 * if absent is refused once one is stored. */
function fakeConnector(initial: KeyBundle | null): FakeConnector {
  let bundle = initial;
  let failingStatus: number | null = null;
  const fetcher: Fetcher = async (path, init) => {
    const method = init?.method ?? "GET";
    if (failingStatus !== null)
      return jsonResponse({ detail: "the connector is unwell" }, failingStatus);
    if (path === "/sync/bundle" && method === "GET") {
      return bundle === null
        ? jsonResponse({ detail: "No key bundle stored for this account" }, 404)
        : jsonResponse({ ...bundle, updated_at: "2026-11-25T10:00:00Z" });
    }
    if (path.startsWith("/sync/bundle") && method === "PUT") {
      if (path === "/sync/bundle?if_absent=true" && bundle !== null) {
        return jsonResponse(
          { detail: { code: "bundle_exists", message: "already stored" } },
          409,
        );
      }
      bundle = JSON.parse(String(init?.body)) as KeyBundle;
      return jsonResponse({ status: "ok" });
    }
    throw new Error(`unexpected request: ${method} ${path}`);
  };
  return {
    fetcher,
    bundle: () => bundle,
    replaceBundle: (next) => {
      bundle = next;
    },
    failWith: (status) => {
      failingStatus = status;
    },
  };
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

/** A store over a connector that holds the bundle of `dek` under `password`. */
async function storeWithPassword(
  dek: Uint8Array,
  password: string,
): Promise<{ store: DataKeyStore; connector: FakeConnector }> {
  const connector = fakeConnector(await wrapDekToBundle(dek, password, 1));
  return { store: createDataKeyStore(connector.fetcher), connector };
}

let session: Map<string, string>;

beforeEach(() => {
  session = stubSessionStorage();
});

afterEach(async () => {
  await (await openRememberedKeys()).clear();
  vi.unstubAllGlobals();
});

describe("unlocking an account", () => {
  it("holds the key the master password unwraps", async () => {
    const dek = generateDek();
    const { store } = await storeWithPassword(dek, "hunter22");

    expect(await store.unlock(ALICE, "hunter22", false)).toEqual({ ok: true });

    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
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

  it("says that an account with no stored key has no master password", async () => {
    const store = createDataKeyStore(fakeConnector(null).fetcher);

    expect(await store.unlock(ALICE, "hunter22", false)).toEqual({
      ok: false,
      failure: { kind: "NO_MASTER_PASSWORD" },
    });
  });

  it.each([
    ["a wrapped key too short to be one", { wrapped_dek: "AAAA" }],
    ["a wrapped key that is not base64", { wrapped_dek: "not base64!" }],
    ["a salt that is not base64", { kdf_salt: "not base64!" }],
  ])(
    "says that a stored key no password can unwrap is damaged: %s",
    async (_name, damage) => {
      const bundle = await wrapDekToBundle(generateDek(), "hunter22", 1);
      const store = createDataKeyStore(
        fakeConnector({ ...bundle, ...damage }).fetcher,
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
    connector.failWith(502);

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
});

describe("setting the first master password", () => {
  it("stores a new key wrapped under the password, and holds it", async () => {
    const connector = fakeConnector(null);
    const store = createDataKeyStore(connector.fetcher);

    expect(await store.setInitialPassword(ALICE, "first-pw", false)).toEqual({
      ok: true,
    });

    const stored = connector.bundle();
    expect(stored).not.toBeNull();
    expect(stored?.key_epoch).toBe(1);
    const recovered = await unwrapBundle(stored as KeyBundle, "first-pw");
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(recovered));
  });

  it("leaves exactly one recoverable key when two tabs set it at once", async () => {
    const connector = fakeConnector(null);
    const store = createDataKeyStore(connector.fetcher);

    const results = await Promise.all([
      store.setInitialPassword(ALICE, "first-tab-pw", false),
      store.setInitialPassword(ALICE, "second-tab-pw", false),
    ]);

    const lost = results.filter((result) => !result.ok);
    expect(lost).toEqual([
      { ok: false, failure: { kind: "MASTER_PASSWORD_ALREADY_SET" } },
    ]);
    // The key held is the one the stored bundle recovers: the loser's was
    // discarded, never held.
    const winnerPassword = results[0].ok ? "first-tab-pw" : "second-tab-pw";
    const recovered = await unwrapBundle(
      connector.bundle() as KeyBundle,
      winnerPassword,
    );
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(recovered));
  });

  it("holds no key after losing to a password set elsewhere, so the tab can ask for that one", async () => {
    const { store } = await storeWithPassword(generateDek(), "winner-pw");

    expect(await store.setInitialPassword(ALICE, "loser-pw", false)).toEqual({
      ok: false,
      failure: { kind: "MASTER_PASSWORD_ALREADY_SET" },
    });

    expect(store.currentFor(ALICE)).toBeNull();
  });

  it("holds and remembers no key when the connector does not take the first password's bundle", async () => {
    const connector = fakeConnector(null);
    const store = createDataKeyStore(connector.fetcher);
    connector.failWith(502);

    expect(
      await store.setInitialPassword(ALICE, "first-pw", true),
    ).toMatchObject({
      ok: false,
      failure: { kind: "REQUEST_FAILED", outcome: { status: 502 } },
    });

    expect(store.currentFor(ALICE)).toBeNull();
    expect(session.has(SESSION_KEY)).toBe(false);
    expect(await rememberedEntries()).toEqual({});
    expect(connector.bundle()).toBeNull();
  });
});

describe("changing the master password from an unlocked tab", () => {
  it("wraps the key the tab holds under the new password, at the same epoch, with no need of the old one", async () => {
    const dek = generateDek();
    const connector = fakeConnector(await wrapDekToBundle(dek, "old-pw", 4));
    const store = createDataKeyStore(connector.fetcher);
    await store.unlock(ALICE, "old-pw", false);

    expect(await store.rewrapHeldKey(ALICE, "new-pw")).toEqual({ ok: true });

    const stored = connector.bundle() as KeyBundle;
    expect(stored.key_epoch).toBe(4);
    expect(b64(await unwrapBundle(stored, "new-pw"))).toBe(bytesToBase64(dek));
    await expect(unwrapBundle(stored, "old-pw")).rejects.toThrow();
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });

  it("changes nothing from a tab that holds no key, or holds another account's", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "old-pw");
    const before = connector.bundle();

    expect(await store.rewrapHeldKey(ALICE, "new-pw")).toEqual({
      ok: false,
      failure: { kind: "LOCKED" },
    });
    await store.unlock(BOB, "old-pw", false);
    expect(await store.rewrapHeldKey(ALICE, "new-pw")).toEqual({
      ok: false,
      failure: { kind: "LOCKED" },
    });

    expect(connector.bundle()).toEqual(before);
  });

  it("leaves the tab and the device holding the key under the new bundle, so a reload opens with it", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "old-pw");
    await store.unlock(ALICE, "old-pw", true);

    await store.rewrapHeldKey(ALICE, "new-pw");

    const afterReload = createDataKeyStore(connector.fetcher);
    expect(await loadedKey(afterReload, ALICE)).toBe(bytesToBase64(dek));
    session.clear();
    const newTab = createDataKeyStore(connector.fetcher);
    expect(await loadedKey(newTab, ALICE)).toBe(bytesToBase64(dek));
  });

  it("refuses to wrap a key the account no longer uses, leaves the stored bundle and drops the key", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "old-pw",
    );
    await store.unlock(ALICE, "old-pw", false);
    // Another device cleared the master password and set a new one, which
    // made a new data key.
    const current = await wrapDekToBundle(generateDek(), "elsewhere-pw", 1);
    connector.replaceBundle(current);

    expect(await store.rewrapHeldKey(ALICE, "new-pw")).toEqual({
      ok: false,
      failure: { kind: "KEY_NOT_CURRENT" },
    });

    expect(connector.bundle()).toEqual(current);
    expect(store.currentFor(ALICE)).toBeNull();
  });

  it("reports a connector that did not take the new bundle, and leaves the stored one", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "old-pw");
    await store.unlock(ALICE, "old-pw", false);
    const before = connector.bundle();
    connector.failWith(503);

    expect(await store.rewrapHeldKey(ALICE, "new-pw")).toMatchObject({
      ok: false,
      failure: { kind: "REQUEST_FAILED", outcome: { status: 503 } },
    });
    expect(connector.bundle()).toEqual(before);
  });
});

describe("what the browser holds for each account", () => {
  it("remembers the key under the account that unlocked, and under nothing else", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");

    await store.unlock(ALICE, "hunter22", true);

    expect(await rememberedEntries()).toEqual({
      [`dek:${ALICE}`]: bytesToBase64(dek),
      [`dek-bundle:${ALICE}`]: connector.bundle()?.wrapped_dek,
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

  it("keeps whether the device remembers the account, and has a device that does hold the key just unwrapped, for an unlock that was asked nothing about the device", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );
    await store.unlock(ALICE, "hunter22", null);
    expect(await rememberedEntries()).toEqual({});

    await store.unlock(ALICE, "hunter22", true);
    // Another device set the master password anew, which made a new key.
    const currentDek = generateDek();
    connector.replaceBundle(
      await wrapDekToBundle(currentDek, "elsewhere-pw", 1),
    );
    await store.unlock(ALICE, "elsewhere-pw", null);

    expect(await rememberedEntries()).toEqual({
      [`dek:${ALICE}`]: bytesToBase64(currentDek),
      [`dek-bundle:${ALICE}`]: connector.bundle()?.wrapped_dek,
    });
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
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });

  it("finds the tab's key again after a reload, for the account it was unlocked for", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", false);

    const afterReload = createDataKeyStore(connector.fetcher);

    expect(await loadedKey(afterReload, ALICE)).toBe(bytesToBase64(dek));
  });

  it("hands out no key that came from another bundle, from the tab or from the device, and drops the tab's", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );
    await store.unlock(ALICE, "hunter22", true);
    // Another device cleared the master password and set a new one, which
    // made a new data key.
    connector.replaceBundle(
      await wrapDekToBundle(generateDek(), "elsewhere-pw", 1),
    );

    const afterReload = createDataKeyStore(connector.fetcher);
    expect(await afterReload.loadForAccount(ALICE)).toMatchObject({
      ok: true,
      body: { key: null, hasMasterPassword: true },
    });
    expect(afterReload.currentFor(ALICE)).toBeNull();
    expect(session.has(SESSION_KEY)).toBe(false);
    // The tab's copy is gone, and the remembered one is not handed out either.
    expect(await loadedKey(afterReload, ALICE)).toBeNull();
  });

  it("keeps the key of a tab that changed the master password while a read of the bundle before it was under way", async () => {
    const dek = generateDek();
    const connector = fakeConnector(await wrapDekToBundle(dek, "hunter22", 1));
    let isNextReadHeld = false;
    let answerHeldRead: () => void = () => undefined;
    const heldRead = new Promise<void>((resolve) => {
      answerHeldRead = resolve;
    });
    const store = createDataKeyStore(async (path, init) => {
      const answer = await connector.fetcher(path, init);
      if (isNextReadHeld && (init?.method ?? "GET") === "GET") {
        isNextReadHeld = false;
        await heldRead;
      }
      return answer;
    });
    await store.unlock(ALICE, "hunter22", false);

    isNextReadHeld = true;
    const loading = loadedKey(store, ALICE);
    expect(await store.rewrapHeldKey(ALICE, "a-new-password")).toEqual({
      ok: true,
    });
    answerHeldRead();

    expect(await loading).toBe(bytesToBase64(dek));
    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });

  it("opens a tab whose own copy is from before another tab changed the master password with the remembered copy", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", true);
    const copyOfTheOtherTab = session.get(SESSION_KEY) ?? "";
    await store.rewrapHeldKey(ALICE, "a-new-password");

    session.set(SESSION_KEY, copyOfTheOtherTab);
    const otherTab = createDataKeyStore(connector.fetcher);

    expect(await loadedKey(otherTab, ALICE)).toBe(bytesToBase64(dek));
    expect(b64(otherTab.currentFor(ALICE))).toBe(bytesToBase64(dek));
    expect(JSON.parse(session.get(SESSION_KEY) ?? "{}")).toMatchObject({
      wrapped_dek: connector.bundle()?.wrapped_dek,
    });
  });

  it("opens again with the key of the current bundle once the account has unlocked with its new password", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );
    await store.unlock(ALICE, "hunter22", true);
    const currentDek = generateDek();
    connector.replaceBundle(
      await wrapDekToBundle(currentDek, "elsewhere-pw", 1),
    );
    const afterReload = createDataKeyStore(connector.fetcher);
    await afterReload.loadForAccount(ALICE);

    await afterReload.unlock(ALICE, "elsewhere-pw", true);

    session.clear();
    const newTab = createDataKeyStore(connector.fetcher);
    expect(await loadedKey(newTab, ALICE)).toBe(bytesToBase64(currentDek));
  });

  it("hands out no kept key that names no bundle, which cannot be told from one the account no longer uses", async () => {
    const dek = generateDek();
    const { store } = await storeWithPassword(dek, "hunter22");
    session.set(
      SESSION_KEY,
      JSON.stringify({ user_id: ALICE, dek: bytesToBase64(dek) }),
    );
    await (await openRememberedKeys()).put(`dek:${BOB}`, bytesToBase64(dek));

    expect(await loadedKey(store, ALICE)).toBeNull();
    expect(await loadedKey(store, BOB)).toBeNull();
  });

  it("hands out no key from a kept entry that holds none, and drops the tab's", async () => {
    const { store, connector } = await storeWithPassword(
      generateDek(),
      "hunter22",
    );
    const wrappedDek = connector.bundle()?.wrapped_dek;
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

  it("says whether the account has a master password when it holds no key", async () => {
    const { store } = await storeWithPassword(generateDek(), "hunter22");
    const storeOfNewAccount = createDataKeyStore(fakeConnector(null).fetcher);

    expect(await store.loadForAccount(ALICE)).toMatchObject({
      ok: true,
      body: { key: null, hasMasterPassword: true },
    });
    expect(await storeOfNewAccount.loadForAccount(ALICE)).toMatchObject({
      ok: true,
      body: { key: null, hasMasterPassword: false },
    });
  });

  it("reports a connector that did not answer the bundle, and keeps the key the tab holds", async () => {
    const dek = generateDek();
    const { store, connector } = await storeWithPassword(dek, "hunter22");
    await store.unlock(ALICE, "hunter22", false);
    connector.failWith(502);

    expect(await store.loadForAccount(ALICE)).toMatchObject({
      ok: false,
      status: 502,
    });

    expect(b64(store.currentFor(ALICE))).toBe(bytesToBase64(dek));
  });

  it("drops a tab's entry that names no account", async () => {
    session.set(SESSION_KEY, bytesToBase64(generateDek()));
    const store = createDataKeyStore(fakeConnector(null).fetcher);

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
