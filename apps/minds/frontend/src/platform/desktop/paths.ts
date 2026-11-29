// Small pieces every desktop method shares.

export const JSON_HEADERS = { "Content-Type": "application/json" } as const;

/** One path segment, escaped. */
export function segment(value: string): string {
  return encodeURIComponent(value);
}
