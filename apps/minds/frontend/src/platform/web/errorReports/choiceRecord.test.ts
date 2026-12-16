// What a browser keeps of an account's answer on reporting, over a storage
// two tabs share and a clock the test moves.

import { describe, expect, it } from "vitest";
import {
  CHOICE_FRESH_FOR_MS,
  CHOICE_RECORD_KEY,
  REFUSAL_OWED_AFTER_MS,
  createChoiceRecord,
} from "./choiceRecord";
import type { ChoiceRecord } from "./choiceRecord";
import { SharedStorage } from "./browserStorage.testing";

/** One more tab of the browser `storage` is, over the clock `now` reads. */
function tabOf(storage: SharedStorage, now: () => number): ChoiceRecord {
  return createChoiceRecord({ ...storage.tab(), now });
}

function clock(startMs = 1_800_000_000_000) {
  const state = { nowMs: startMs };
  return {
    now: () => state.nowMs,
    advance(ms: number) {
      state.nowMs += ms;
    },
  };
}

describe("createChoiceRecord", () => {
  it("knows nothing of an account it never learned of", () => {
    const time = clock();
    const record = tabOf(new SharedStorage(), time.now);

    expect(record.fresh("user-1")).toBeNull();
    expect(record.isRefused("user-1")).toBe(false);
  });

  it("holds what it learned for a minute, and nothing after", () => {
    const time = clock();
    const record = tabOf(new SharedStorage(), time.now);

    record.learn("user-1", true, time.now());
    expect(record.fresh("user-1")).toEqual({ answer: true });

    time.advance(CHOICE_FRESH_FOR_MS);
    expect(record.fresh("user-1")).toEqual({ answer: true });
    time.advance(1);
    expect(record.fresh("user-1")).toBeNull();
  });

  it("tells an account that never answered from one it knows nothing of", () => {
    const time = clock();
    const record = tabOf(new SharedStorage(), time.now);

    record.learn("user-1", null, time.now());

    expect(record.fresh("user-1")).toEqual({ answer: null });
  });

  it("counts what it learned from when the read was begun, not from when it was told", () => {
    const time = clock();
    const record = tabOf(new SharedStorage(), time.now);
    const begunAt = time.now();

    time.advance(CHOICE_FRESH_FOR_MS - 1_000);
    record.learn("user-1", true, begunAt);
    expect(record.fresh("user-1")).toEqual({ answer: true });

    time.advance(1_001);
    expect(record.fresh("user-1")).toBeNull();
  });

  it("keeps what it learned later over what a read begun earlier answers", () => {
    const time = clock();
    const record = tabOf(new SharedStorage(), time.now);
    const readBegunAt = time.now();

    time.advance(500);
    record.learn("user-1", false, time.now());
    time.advance(500);
    record.learn("user-1", true, readBegunAt);

    expect(record.fresh("user-1")).toEqual({ answer: false });
  });

  it("holds one account's answer, and reads another account's as nothing known", () => {
    const time = clock();
    const record = tabOf(new SharedStorage(), time.now);

    record.learn("user-1", true, time.now());
    expect(record.fresh("user-2")).toBeNull();

    // Another account's answer replaces it, whenever each was learned.
    record.learn("user-2", false, time.now() - 5_000);
    expect(record.fresh("user-2")).toEqual({ answer: false });
    expect(record.fresh("user-1")).toBeNull();
  });

  it("holds in every tab of the browser what one tab learned", () => {
    const time = clock();
    const storage = new SharedStorage();
    const first = tabOf(storage, time.now);
    const second = tabOf(storage, time.now);

    first.learn("user-1", true, time.now());

    expect(second.fresh("user-1")).toEqual({ answer: true });
  });

  it("holds a no that was asked for, in every tab, whatever is learned meanwhile", () => {
    const time = clock();
    const storage = new SharedStorage();
    const first = tabOf(storage, time.now);
    const second = tabOf(storage, time.now);
    first.learn("user-1", true, time.now());

    first.refuse("user-1");
    // A read another tab begins before the connector has stored the no.
    time.advance(200);
    second.learn("user-1", true, time.now());

    expect(first.isRefused("user-1")).toBe(true);
    expect(second.isRefused("user-1")).toBe(true);
    expect(second.isRefused("user-2")).toBe(false);
  });

  it("holds a no whose write was answered and not stored for a minute from when it was asked for", () => {
    const time = clock();
    const record = tabOf(new SharedStorage(), time.now);

    record.refuse("user-1");
    time.advance(1_000);
    record.refusalFailed("user-1");

    time.advance(CHOICE_FRESH_FOR_MS - 1_000);
    expect(record.isRefused("user-1")).toBe(true);
    time.advance(1);
    expect(record.isRefused("user-1")).toBe(false);
    expect(record.isRefusalOwed("user-1")).toBe(false);
  });

  it("holds a no whose write was never answered for as long as it takes, and owes the connector that no", () => {
    const time = clock();
    const storage = new SharedStorage();
    const record = tabOf(storage, time.now);

    record.refuse("user-1");
    // While the write may still be under way, nothing is owed.
    time.advance(REFUSAL_OWED_AFTER_MS);
    expect(record.isRefusalOwed("user-1")).toBe(false);

    // The page was closed before the connector answered.
    time.advance(1);
    const later = tabOf(storage, time.now);
    expect(later.isRefusalOwed("user-1")).toBe(true);
    expect(later.isRefusalOwed("user-2")).toBe(false);
    time.advance(24 * 60 * 60 * 1000);
    expect(later.isRefused("user-1")).toBe(true);
    expect(later.isRefusalOwed("user-1")).toBe(true);
  });

  it("lets a no go once the connector has stored it, or a yes that was asked for after it", () => {
    const time = clock();
    const storage = new SharedStorage();
    const record = tabOf(storage, time.now);

    record.refuse("user-1");
    record.clearRefusal("user-1");

    expect(tabOf(storage, time.now).isRefused("user-1")).toBe(false);
    expect(record.isRefusalOwed("user-1")).toBe(false);
    // Another account's is left alone.
    record.refuse("user-2");
    record.clearRefusal("user-1");
    expect(record.isRefused("user-2")).toBe(true);
  });

  it("forgets everything when asked to", () => {
    const time = clock();
    const record = tabOf(new SharedStorage(), time.now);
    record.learn("user-1", true, time.now());
    record.refuse("user-1");

    record.forget();

    expect(record.fresh("user-1")).toBeNull();
    expect(record.isRefused("user-1")).toBe(false);
  });

  it("reads what it cannot read, and what is stamped later than now, as nothing known", () => {
    const time = clock();
    const storage = new SharedStorage();
    const record = tabOf(storage, time.now);

    storage.setItem(CHOICE_RECORD_KEY, "not json");
    expect(record.fresh("user-1")).toBeNull();
    storage.setItem(CHOICE_RECORD_KEY, JSON.stringify({ accountId: "user-1" }));
    expect(record.fresh("user-1")).toBeNull();
    storage.setItem(
      CHOICE_RECORD_KEY,
      JSON.stringify({
        accountId: "user-1",
        answer: "yes",
        learnedAtMs: time.now(),
      }),
    );
    expect(record.fresh("user-1")).toBeNull();

    // A clock that was set back leaves a record stamped in the future,
    // which says nothing and gives way to whatever is learned next.
    storage.setItem(
      CHOICE_RECORD_KEY,
      JSON.stringify({
        accountId: "user-1",
        answer: true,
        learnedAtMs: time.now() + 3_600_000,
      }),
    );
    expect(record.fresh("user-1")).toBeNull();
    record.learn("user-1", false, time.now());
    expect(record.fresh("user-1")).toEqual({ answer: false });
  });

  it("never throws when the browser will keep nothing more", () => {
    const time = clock();
    const storage = new SharedStorage();
    const record = tabOf(storage, time.now);
    storage.isFull = true;

    expect(() => record.learn("user-1", true, time.now())).not.toThrow();
    expect(() => record.refuse("user-1")).not.toThrow();
    expect(record.fresh("user-1")).toBeNull();
  });

  it("tells a tab what another tab learned, and not what the tab learned itself", () => {
    const time = clock();
    const storage = new SharedStorage();
    const first = tabOf(storage, time.now);
    const second = tabOf(storage, time.now);
    const heard: [string, boolean | null][] = [];
    const stop = second.onLearnedElsewhere((accountId, answer) =>
      heard.push([accountId, answer]),
    );

    first.learn("user-1", true, time.now());
    second.learn("user-1", false, time.now());
    first.refuse("user-1");
    expect(heard).toEqual([["user-1", true]]);

    stop();
    first.learn("user-1", null, time.now());
    expect(heard).toHaveLength(1);
  });
});
