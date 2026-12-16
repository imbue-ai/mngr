// A browser's storage as the tabs of one browser share it: what one tab
// writes every tab reads, and every other tab is told of.

import type { ChoiceRecordDeps, ChoiceStorage } from "./choiceRecord";

/** One tab's hold on the browser's storage. */
export interface TabStorage {
  readonly storage: ChoiceStorage;
  readonly onChangedElsewhere: NonNullable<
    ChoiceRecordDeps["onChangedElsewhere"]
  >;
}

export class SharedStorage {
  private readonly values = new Map<string, string>();
  private readonly listeners = new Map<
    object,
    Set<(key: string | null) => void>
  >();
  /** A browser that will keep nothing more refuses every write. */
  isFull = false;

  /** What the browser holds under `key`, whichever tab wrote it. */
  getItem(key: string): string | null {
    return this.values.get(key) ?? null;
  }

  /** Put a value in place as something other than a tab of the page did. */
  setItem(key: string, value: string): void {
    this.values.set(key, value);
  }

  private tell(key: string, writer: object): void {
    for (const [tab, listeners] of this.listeners)
      if (tab !== writer) for (const listener of [...listeners]) listener(key);
  }

  /** The storage as one more tab of the browser holds it. */
  tab(): TabStorage {
    const tab = {};
    const listeners = new Set<(key: string | null) => void>();
    this.listeners.set(tab, listeners);
    return {
      storage: {
        getItem: (key) => this.getItem(key),
        setItem: (key, value) => {
          if (this.isFull) throw new Error("QuotaExceededError");
          this.values.set(key, value);
          this.tell(key, tab);
        },
        removeItem: (key) => {
          this.values.delete(key);
          this.tell(key, tab);
        },
      },
      onChangedElsewhere: (listener) => {
        listeners.add(listener);
        return () => {
          listeners.delete(listener);
        };
      },
    };
  }
}
