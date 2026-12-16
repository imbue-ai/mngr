// What this browser keeps of an account's answer on reporting its errors,
// in storage every tab of the browser reads, so that what one tab learns or
// is told holds in all of them with nothing passed between them
// (specs/web-desktop-consolidation/phase_5_web_error_reporting.md, section 8.5).
//
// Two things are kept. The record is what the connector stores, as this
// browser last learned it. The refusal is a no that was asked for in this
// browser: it holds from the moment it is asked for, before the connector has
// stored it, and whatever is read of the connector meanwhile. A refusal the
// connector never answered, because the page was closed first, holds until
// the connector has stored it, and is owed to the connector meanwhile.

/** How long what the browser learned is acted on, and how long a no that was
 * asked for holds by itself. A report is never sent on the strength of an
 * answer learned longer ago. */
export const CHOICE_FRESH_FOR_MS = 60_000;

/** How long a no may go unanswered before the page that asked for it is
 * taken to be gone, and the no to be owed to the connector. A write that is
 * still under way after this long is sent a second time, which changes
 * nothing. */
export const REFUSAL_OWED_AFTER_MS = 15_000;

export const CHOICE_RECORD_KEY = "imbue-studio/error-reports/choice";
const REFUSAL_KEY = "imbue-studio/error-reports/refusal";

/** The part of a browser's storage the record uses. */
export type ChoiceStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">;

export interface ChoiceRecordDeps {
  readonly storage: ChoiceStorage;
  readonly now?: () => number;
  /** Subscribes to the changes other tabs of the browser make to the
   * storage, each named by its key (null for a storage that was cleared),
   * and answers what unsubscribes. Left out, nothing is heard of them. */
  readonly onChangedElsewhere?: (
    listener: (key: string | null) => void,
  ) => () => void;
}

/** The running page's hold on its browser's storage: what it keeps there,
 * and what tells it of a change another tab made. Null for a browser that
 * lets the page keep nothing. */
export function pageStorage(): Pick<
  ChoiceRecordDeps,
  "storage" | "onChangedElsewhere"
> | null {
  try {
    if (typeof window === "undefined") return null;
    const storage = window.localStorage;
    // A browser that keeps nothing for the page refuses here.
    storage.getItem(CHOICE_RECORD_KEY);
    return {
      storage,
      onChangedElsewhere(listener) {
        const heard = (event: StorageEvent): void => {
          if (event.storageArea === storage) listener(event.key);
        };
        window.addEventListener("storage", heard);
        return () => window.removeEventListener("storage", heard);
      },
    };
  } catch {
    return null;
  }
}

/** A storage that lasts as long as the page does, for the record of a
 * browser that keeps nothing for the page. */
export function memoryStorage(): ChoiceStorage {
  const values = new Map<string, string>();
  return {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => void values.set(key, value),
    removeItem: (key) => void values.delete(key),
  };
}

export interface ChoiceRecord {
  /** What the connector stores for `accountId`, as this browser learned it
   * within the last minute: an answer of null is an account that never gave
   * one. Null when nothing that recent is known of the account. */
  fresh(accountId: string): { readonly answer: boolean | null } | null;
  /** Whether a no asked for in this browser, for `accountId`, holds: one
   * the connector has yet to answer, or one it answered without storing it
   * within the last minute. */
  isRefused(accountId: string): boolean;
  /** Whether a no asked for in this browser was never answered: the page
   * that asked was closed before the connector said whether it stored it. */
  isRefusalOwed(accountId: string): boolean;
  /** Take what a read or a write learned of the connector's answer, as of
   * `asOfMs`. Something learned of the same account as of later stands. */
  learn(accountId: string, answer: boolean | null, asOfMs: number): void;
  /** A no was asked for, now. */
  refuse(accountId: string): void;
  /** The connector answered the no without storing it. It holds for a
   * minute from when it was asked for, and is owed no longer: whoever asked
   * was told that it was not stored. */
  refusalFailed(accountId: string): void;
  /** Nothing is left of the no: the connector stored it, which the record
   * now says, or stored a yes that was asked for after it. */
  clearRefusal(accountId: string): void;
  /** Keep nothing of any account: the browser was signed out. */
  forget(): void;
  /** Call `listener` with what another tab of the browser learned. */
  onLearnedElsewhere(
    listener: (accountId: string, answer: boolean | null) => void,
  ): () => void;
}

interface Learned {
  readonly accountId: string;
  readonly answer: boolean | null;
  readonly learnedAtMs: number;
}

interface Refusal {
  readonly accountId: string;
  readonly atMs: number;
  /** Whether the connector answered the write, without storing the no. */
  readonly isAnswered: boolean;
}

function parsed(text: string | null): Record<string, unknown> | null {
  if (text === null) return null;
  try {
    const value: unknown = JSON.parse(text);
    return typeof value === "object" && value !== null && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

function learnedOf(text: string | null): Learned | null {
  const value = parsed(text);
  if (value === null) return null;
  const { accountId, answer, learnedAtMs } = value;
  if (typeof accountId !== "string" || typeof learnedAtMs !== "number")
    return null;
  if (answer !== null && typeof answer !== "boolean") return null;
  return { accountId, answer, learnedAtMs };
}

function refusalOf(text: string | null): Refusal | null {
  const value = parsed(text);
  if (value === null) return null;
  const { accountId, atMs, isAnswered } = value;
  return typeof accountId === "string" && typeof atMs === "number"
    ? { accountId, atMs, isAnswered: isAnswered === true }
    : null;
}

export function createChoiceRecord(deps: ChoiceRecordDeps): ChoiceRecord {
  const { storage } = deps;
  const now = deps.now ?? Date.now;

  // A time later than now was stamped by a clock that has since been set
  // back, and says nothing of how long ago it was.
  function isWithinTheMinute(atMs: number): boolean {
    const age = now() - atMs;
    return age >= 0 && age <= CHOICE_FRESH_FOR_MS;
  }

  function read(key: string): string | null {
    try {
      return storage.getItem(key);
    } catch {
      return null;
    }
  }

  // A browser that will keep nothing more leaves the record as it was, and
  // an answer that was not kept is read from the connector again.
  function write(key: string, value: object | null): void {
    try {
      if (value === null) storage.removeItem(key);
      else storage.setItem(key, JSON.stringify(value));
    } catch {
      return;
    }
  }

  function refusalOfAccount(accountId: string): Refusal | null {
    const refusal = refusalOf(read(REFUSAL_KEY));
    return refusal !== null && refusal.accountId === accountId ? refusal : null;
  }

  return {
    fresh(accountId) {
      const learned = learnedOf(read(CHOICE_RECORD_KEY));
      if (learned === null || learned.accountId !== accountId) return null;
      return isWithinTheMinute(learned.learnedAtMs)
        ? { answer: learned.answer }
        : null;
    },

    isRefused(accountId) {
      const refusal = refusalOfAccount(accountId);
      return (
        refusal !== null &&
        (!refusal.isAnswered || isWithinTheMinute(refusal.atMs))
      );
    },

    isRefusalOwed(accountId) {
      const refusal = refusalOfAccount(accountId);
      if (refusal === null || refusal.isAnswered) return false;
      const age = now() - refusal.atMs;
      return age < 0 || age > REFUSAL_OWED_AFTER_MS;
    },

    learn(accountId, answer, asOfMs) {
      const held = learnedOf(read(CHOICE_RECORD_KEY));
      if (
        held !== null &&
        held.accountId === accountId &&
        held.learnedAtMs > asOfMs &&
        held.learnedAtMs <= now()
      )
        return;
      const learned: Learned = { accountId, answer, learnedAtMs: asOfMs };
      write(CHOICE_RECORD_KEY, learned);
    },

    refuse(accountId) {
      const refusal: Refusal = { accountId, atMs: now(), isAnswered: false };
      write(REFUSAL_KEY, refusal);
    },

    refusalFailed(accountId) {
      const refusal = refusalOfAccount(accountId);
      if (refusal === null) return;
      const answered: Refusal = { ...refusal, isAnswered: true };
      write(REFUSAL_KEY, answered);
    },

    clearRefusal(accountId) {
      if (refusalOfAccount(accountId) !== null) write(REFUSAL_KEY, null);
    },

    forget() {
      write(CHOICE_RECORD_KEY, null);
      write(REFUSAL_KEY, null);
    },

    onLearnedElsewhere(listener) {
      if (deps.onChangedElsewhere === undefined) return () => undefined;
      return deps.onChangedElsewhere((key) => {
        if (key !== CHOICE_RECORD_KEY) return;
        const learned = learnedOf(read(CHOICE_RECORD_KEY));
        if (learned !== null) listener(learned.accountId, learned.answer);
      });
    },
  };
}
