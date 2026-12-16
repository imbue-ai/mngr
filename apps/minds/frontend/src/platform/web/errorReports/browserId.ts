// The random id this browser's reports carry, so that Sentry can count the
// browsers a failure reached. The browser makes it and keeps it, and no
// server maps it to an account.

import type { ChoiceStorage } from "./choiceRecord";

export const BROWSER_ID_KEY = "imbue-studio/error-reports/browser-id";

const BROWSER_ID_PATTERN = /^[0-9a-f]{32}$/;
const BROWSER_ID_BYTES = 16;

/** A new random id, of the shape the browser's own has. */
export function randomId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(BROWSER_ID_BYTES));
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join(
    "",
  );
}

/** The id `storage` holds, or a new one it holds from now on. Null for a
 * browser that keeps nothing for the page, which then reports nothing. */
export function browserIdIn(storage: ChoiceStorage): string | null {
  try {
    const held = storage.getItem(BROWSER_ID_KEY);
    if (held !== null && BROWSER_ID_PATTERN.test(held)) return held;
    storage.setItem(BROWSER_ID_KEY, randomId());
    // Read back, so that two tabs which made one at the same moment go on
    // with the same one.
    const kept = storage.getItem(BROWSER_ID_KEY);
    return kept !== null && BROWSER_ID_PATTERN.test(kept) ? kept : null;
  } catch {
    return null;
  }
}
