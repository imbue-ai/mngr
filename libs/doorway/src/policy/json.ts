/** A value as JSON holds one: what a policy, a config and a catalog are read as before anything is known of them. */
export type JsonValue = string | number | boolean | null | readonly JsonValue[] | JsonObject;

export interface JsonObject {
  readonly [key: string]: JsonValue;
}

export function isJsonObject(value: JsonValue | undefined): value is JsonObject {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function isJsonArray(value: JsonValue | undefined): value is readonly JsonValue[] {
  return Array.isArray(value);
}

/** The member of an object under `key`, or undefined when the object holds none of its own. */
export function memberOf(object: JsonObject, key: string): JsonValue | undefined {
  return Object.hasOwn(object, key) ? object[key] : undefined;
}

export function isStringArray(value: JsonValue | undefined): value is readonly string[] {
  return Array.isArray(value) && value.every((item) => typeof item === 'string');
}

/** The value a text holds as JSON. Throws `SyntaxError` for a text that is not JSON. */
export function parseJson(text: string): JsonValue {
  return JSON.parse(text) as JsonValue;
}

/** Whether two values are the same JSON: lists in the same order, objects with the same members in any order. */
export function isJsonEqual(left: JsonValue, right: JsonValue): boolean {
  if (isJsonArray(left) || isJsonArray(right)) {
    return (
      isJsonArray(left) &&
      isJsonArray(right) &&
      left.length === right.length &&
      left.every((item, index) => isJsonEqual(item, right[index] as JsonValue))
    );
  }
  if (isJsonObject(left) || isJsonObject(right)) {
    if (!isJsonObject(left) || !isJsonObject(right)) {
      return false;
    }
    const leftKeys = Object.keys(left);
    return (
      leftKeys.length === Object.keys(right).length &&
      leftKeys.every((key) => {
        const rightMember = memberOf(right, key);
        return rightMember !== undefined && isJsonEqual(left[key] as JsonValue, rightMember);
      })
    );
  }
  return left === right;
}

/**
 * Order two texts by their code units, which is one order on every machine
 * and in every language an answer is compared in, as a locale's order is not.
 */
export function compareText(left: string, right: string): number {
  if (left === right) {
    return 0;
  }
  return left < right ? -1 : 1;
}
