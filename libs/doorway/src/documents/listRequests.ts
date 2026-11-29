import { formatAnswer, requireKnownEntries, type Document } from './document.js';

const KNOWN_ENTRIES: ReadonlySet<string> = new Set();

/**
 * Answers no request: a machine that runs this doorway keeps its own
 * requests, which its owner reads through the `requests` operation, and
 * keeps none for a desktop to file with itself.
 */
export function listRequests(document: Document): readonly string[] {
  requireKnownEntries(document, KNOWN_ENTRIES, 'list-requests');
  return [formatAnswer('FILED_PERMISSION_REQUESTS', '[]')];
}
