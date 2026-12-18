// The web client's callback address: what a visit leaves for the tab that
// waits, what it shows, and the entries it removes
// (specs/web-own-browser-sign-in/spec.md, section 4.5).

import { describe, expect, it } from "vitest";
import casesDocument from "../../../../sign-in-callback-cases.json";
import {
  readSignInCallback,
  removeOldSignInCallbacks,
  signInCallbackKey,
  writeSignInCallback,
} from "./callbackEntries";
import type { CallbackStorage } from "./callbackEntries";
import {
  NO_SIGN_IN_TO_FINISH_SENTENCE,
  SIGN_IN_CALLBACK_KEPT_SENTENCE,
  SIGN_IN_CALLBACK_NOT_KEPT_SENTENCE,
  SIGN_IN_CALLBACK_ROUTE,
  finishSignInCallback,
} from "./callbackPage";
import { memoryOriginStorage, storageKeysOf } from "./callbackStorage.testing";

// The path the web build is served under (`ROUTE_PREFIX` in vite.web.config.ts).
const ROUTE_PREFIX = "/web";
const NOW_MS = Date.parse("2026-12-10T12:00:00Z");
const MINUTE_MS = 60_000;
const STATE = "5f0c9a1e.cGF5bG9hZA.41873";
const CALLBACK = `code=c-7731&state=${STATE}`;

/** A storage a browser lets nothing be written to. */
function refusingStorage(): CallbackStorage {
  return {
    ...memoryOriginStorage(),
    setItem: () => {
      throw new DOMException("The quota has been exceeded.", "QuotaExceededError");
    },
  };
}

interface Visit {
  sentence: string | null;
  done: string[];
}

function visit(fragment: string, storage: CallbackStorage | null, path = casesDocument.callback_path): Visit {
  const done: string[] = [];
  const sentence = finishSignInCallback({
    routePrefix: ROUTE_PREFIX,
    path,
    fragment,
    storage,
    now: () => NOW_MS,
    removeFragment: () => done.push("fragment removed"),
    closeTab: () => done.push("tab closed"),
  });
  return { sentence, done };
}

describe("the callback address", () => {
  it("is at the path the connector's deploy names", () => {
    expect(`${ROUTE_PREFIX}${SIGN_IN_CALLBACK_ROUTE}`).toBe(casesDocument.callback_path);
  });

  it("leaves the callback under its state, takes it out of the address, and says the tab can go", () => {
    const storage = memoryOriginStorage();

    const { sentence, done } = visit(`#${CALLBACK}`, storage);

    expect(sentence).toBe(SIGN_IN_CALLBACK_KEPT_SENTENCE);
    expect(sentence).toBe("You're almost done. Go back to the Imbue Studio tab to finish. You can close this tab.");
    expect(storageKeysOf(storage)).toEqual([`minds.signInCallback.${STATE}`]);
    expect(storage.getItem(`minds.signInCallback.${STATE}`)).toBe(
      JSON.stringify({ parameters: CALLBACK, receivedAt: NOW_MS }),
    );
    expect(done).toEqual(["fragment removed", "tab closed"]);
  });

  it("leaves a provider's refusal as it leaves a code", () => {
    const storage = memoryOriginStorage();
    const refusal = `error=access_denied&state=${STATE}`;

    visit(`#${refusal}`, storage);

    expect(readSignInCallback(storage, STATE)).toEqual({ parameters: refusal, receivedAt: NOW_MS });
  });

  it.each(["", "#", "#code=c-7731", "#state="])(
    "has no sign-in to finish, and does nothing else, at the fragment %j",
    (fragment) => {
      const storage = memoryOriginStorage();

      const { sentence, done } = visit(fragment, storage);

      expect(sentence).toBe(NO_SIGN_IN_TO_FINISH_SENTENCE);
      expect(sentence).toBe("There is no sign-in to finish here.");
      expect(storage.length).toBe(0);
      expect(done).toEqual([]);
    },
  );

  it.each<[string, CallbackStorage | null]>([
    ["keeps no storage for the origin", null],
    ["refuses the write", refusingStorage()],
  ])("says so, with the callback taken out of the address, in a browser that %s", (_case, storage) => {
    const { sentence, done } = visit(`#${CALLBACK}`, storage);

    expect(sentence).toBe(SIGN_IN_CALLBACK_NOT_KEPT_SENTENCE);
    expect(done).toEqual(["fragment removed"]);
  });

  it.each(["/web/", "/web/sign-in-callback/", "/web/workspace/sign-in-callback", "/sign-in-callback"])(
    "is no other address: %s gets the app",
    (path) => {
      const storage = memoryOriginStorage();

      const { sentence, done } = visit(`#${CALLBACK}`, storage, path);

      expect(sentence).toBeNull();
      expect(storage.length).toBe(0);
      expect(done).toEqual([]);
    },
  );

  it("removes every entry that is older than twenty minutes at each visit, and leaves what is not its own alone", () => {
    const storage = memoryOriginStorage();
    writeSignInCallback(storage, "old", { parameters: "code=1&state=old", receivedAt: NOW_MS - 20 * MINUTE_MS - 1 });
    writeSignInCallback(storage, "recent", { parameters: "code=2&state=recent", receivedAt: NOW_MS - 20 * MINUTE_MS });
    storage.setItem(signInCallbackKey("unreadable"), "not an entry");
    storage.setItem("minds.somethingElse", "kept");

    visit("", storage);

    expect(storageKeysOf(storage).sort()).toEqual(["minds.signInCallback.recent", "minds.somethingElse"]);
  });
});

describe("the entries", () => {
  it("are read back as they were written, and an entry that is not one reads as none", () => {
    const storage = memoryOriginStorage();
    writeSignInCallback(storage, STATE, { parameters: CALLBACK, receivedAt: NOW_MS });
    storage.setItem(signInCallbackKey("other"), JSON.stringify({ parameters: 7 }));

    expect(readSignInCallback(storage, STATE)).toEqual({ parameters: CALLBACK, receivedAt: NOW_MS });
    expect(readSignInCallback(storage, "other")).toBeNull();
    expect(readSignInCallback(storage, "missing")).toBeNull();
  });

  it("are left as they are by a storage that cannot be listed", () => {
    const storage: CallbackStorage = {
      ...memoryOriginStorage(),
      key: () => {
        throw new DOMException("The operation is insecure.", "SecurityError");
      },
      length: 1,
    };

    expect(() => removeOldSignInCallbacks(storage, NOW_MS)).not.toThrow();
  });
});
