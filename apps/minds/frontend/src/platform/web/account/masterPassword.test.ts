// The web's master password group over a data key store the test answers
// for: what it makes of an operation that throws, and of an account the
// browser is not signed in to. What each operation does at the connector is
// the data key store's and the adapter's to show (dataKey.test.ts and
// ../adapter.test.ts).

import { afterEach, describe, expect, it, vi } from "vitest";
import type { DataKeyStore } from "./dataKey";
import { createWebMasterPassword } from "./masterPassword";
import type { WebSession } from "./session";

const ACCOUNT = "user-1";

function groupOver(dataKey: Partial<DataKeyStore>, signedInId = ACCOUNT) {
  return createWebMasterPassword({
    connector: () => {
      throw new Error("the group sent a request the test did not expect");
    },
    session: { accountId: () => signedInId } as unknown as WebSession,
    dataKey: dataKey as DataKeyStore,
    records: {
      list: () => Promise.resolve({ ok: true, value: [] }),
    },
  });
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("the web's master password group", () => {
  it("answers an operation that threw as a failed request with what was thrown, and never rejects", async () => {
    const logged = vi
      .spyOn(console, "error")
      .mockImplementation(() => undefined);
    const outOfMemory = () => Promise.reject(new Error("out of memory"));
    const group = groupOver({
      loadForAccount: outOfMemory,
      setPassword: outOfMemory,
      changePassword: outOfMemory,
      removePassword: outOfMemory,
      unlock: outOfMemory,
    });

    for (const answered of [
      await group.read(ACCOUNT),
      await group.set(ACCOUNT, "hunter22"),
      await group.change(ACCOUNT, "hunter22"),
      await group.remove(ACCOUNT),
      await group.unlock(ACCOUNT, "hunter22", false),
    ])
      expect(answered).toEqual({
        ok: false,
        refusal: {
          kind: "REQUEST_FAILED",
          message: "out of memory",
          outcome: { status: 0, body: null },
        },
      });
    expect(logged).toHaveBeenCalledTimes(5);
  });

  it("asks nothing of the data key store for a browser that is signed out", async () => {
    const unlock = vi.fn();
    const group = groupOver({ unlock }, "");

    expect(await group.unlock(ACCOUNT, "hunter22", false)).toEqual({
      ok: false,
      refusal: {
        kind: "REQUEST_FAILED",
        message: "You are signed out of Imbue Studio.",
        outcome: {
          status: 401,
          body: { error: "You are signed out of Imbue Studio." },
        },
      },
    });
    expect(unlock).not.toHaveBeenCalled();
  });

  it("words each refusal of the data key store in a sentence fit to show", async () => {
    const group = groupOver({
      unlock: () =>
        Promise.resolve({ ok: false, failure: { kind: "DAMAGED_KEY_BUNDLE" } }),
      changePassword: () =>
        Promise.resolve({ ok: false, failure: { kind: "KEY_NOT_CURRENT" } }),
    });

    expect(await group.unlock(ACCOUNT, "hunter22", false)).toEqual({
      ok: false,
      refusal: {
        kind: "DAMAGED_KEY_BUNDLE",
        message:
          "The account's stored key is damaged, so no password can unlock it. Change the master password from a device where the account is still unlocked, or contact support.",
      },
    });
    expect(await group.change(ACCOUNT, "hunter22")).toEqual({
      ok: false,
      refusal: {
        kind: "KEY_NOT_CURRENT",
        message:
          "The account's master password was set or changed on another device since it was entered here. Enter the current one, then try again.",
      },
    });
  });

  it("answers a removal whose default key kept being replaced as a key that is not current, and says that nothing asks for a password", async () => {
    const group = groupOver({
      removePassword: () =>
        Promise.resolve({
          ok: false,
          failure: { kind: "DEFAULT_KEY_KEPT_CHANGING" },
        }),
    });

    expect(await group.remove(ACCOUNT)).toEqual({
      ok: false,
      refusal: {
        kind: "KEY_NOT_CURRENT",
        message:
          "The account's key was replaced while its master password was being removed, so nothing was changed. Try again.",
      },
    });
  });
});
