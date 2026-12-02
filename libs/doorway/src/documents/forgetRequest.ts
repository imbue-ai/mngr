import { requireKnownEntries, type Document } from './document.js';

const KNOWN_ENTRIES: ReadonlySet<string> = new Set(['request_id']);

/**
 * Does nothing: no desktop keeps a queue for a machine that runs this
 * doorway, so there is no copy to drop and no desktop to withdraw one from.
 * A request such a machine keeps is answered through the `requests/resolve`
 * operation.
 */
export function forgetRequest(document: Document): readonly string[] {
  requireKnownEntries(document, KNOWN_ENTRIES, 'forget-request');
  return [];
}
