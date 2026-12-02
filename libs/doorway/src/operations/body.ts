import { isJsonObject, isStringArray, memberOf, type JsonObject, type JsonValue } from '../policy/json.js';
import { OperationRefusal } from './refusal.js';

/** Reading the members of an operation's body, each refused with `BAD_REQUEST` when it is not what the operation takes. */

function badRequest(message: string): OperationRefusal {
  return new OperationRefusal('BAD_REQUEST', message);
}

const BASE64_CHARACTERS_PATTERN = /^[A-Za-z0-9+/]*={0,2}$/;

/** Whether a text is padded base64. Checked without a repeated group, which runs out of stack on a few megabytes. */
export function isBase64(encoded: string): boolean {
  return encoded.length % 4 === 0 && BASE64_CHARACTERS_PATTERN.test(encoded);
}

/** Refuse a body with a member the operation does not take: one sent by mistake would otherwise be dropped unseen. */
export function requireKnownMembers(body: JsonObject, known: readonly string[]): void {
  const unknown = Object.keys(body).filter((key) => !known.includes(key));
  if (unknown.length > 0) {
    throw badRequest(`The body has members this operation does not take: ${unknown.join(', ')}.`);
  }
}

export function requireText(body: JsonObject, key: string): string {
  const value = memberOf(body, key);
  if (typeof value !== 'string') {
    throw badRequest(`The body's ${key} must be a string.`);
  }
  return value;
}

export function requireNonEmptyText(body: JsonObject, key: string): string {
  const value = requireText(body, key);
  if (value === '') {
    throw badRequest(`The body's ${key} must not be empty.`);
  }
  return value;
}

export function requireBoolean(body: JsonObject, key: string): boolean {
  const value = memberOf(body, key);
  if (typeof value !== 'boolean') {
    throw badRequest(`The body's ${key} must be true or false.`);
  }
  return value;
}

export function requireTextList(body: JsonObject, key: string): readonly string[] {
  const value = memberOf(body, key);
  if (!isStringArray(value)) {
    throw badRequest(`The body's ${key} must be a list of strings.`);
  }
  return value;
}

export function optionalObject(body: JsonObject, key: string): JsonObject | null {
  const value: JsonValue | undefined = memberOf(body, key);
  if (value === undefined || value === null) {
    return null;
  }
  if (!isJsonObject(value)) {
    throw badRequest(`The body's ${key} must be an object.`);
  }
  return value;
}
