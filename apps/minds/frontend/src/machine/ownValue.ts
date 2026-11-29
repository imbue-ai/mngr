// Reading a table that is a plain object by a key the app did not write.

/** What `table` itself holds under `key`, or undefined when it holds nothing
 * there. A key a machine or an agent supplied may name what every object
 * inherits (`constructor`, `__proto__`), which a bare `table[key]` would
 * answer with. */
export function ownValue<Value>(table: Readonly<Record<string, Value>>, key: string): Value | undefined {
  return Object.hasOwn(table, key) ? table[key] : undefined;
}
