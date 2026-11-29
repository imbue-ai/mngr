// A newer connector may answer a value an older front end was not built
// with. Code that switches on a value read from a connector answer narrows
// it here first, and handles "unknown" by showing the entry without offering
// to act on it.

export type Known<T extends string> = T | "unknown";

/** `value` when it is one of `known`, else "unknown". */
export function knownOr<T extends string>(
  value: unknown,
  known: readonly T[],
): Known<T> {
  return typeof value === "string" &&
    (known as readonly string[]).includes(value)
    ? (value as T)
    : "unknown";
}
