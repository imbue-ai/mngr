// The answer of a method whose feature the web does not have. A capability
// hides every such feature, so a page never calls one; a page that did
// anyway is answered what a request nobody answered is, which every caller
// already reads, and never a success.

import type { ClientResult } from "../result";

export function notOffered<T = unknown>(): ClientResult<T> {
  return { ok: false, status: 0, body: null, answeredBy: "nobody" };
}
