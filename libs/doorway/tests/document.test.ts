import { describe, expect, it } from 'vitest';

import {
  completedAnswer,
  failedAnswer,
  formatAnswer,
  formatFlagAnswer,
  parseDocument,
  requireKnownEntries,
} from '../src/documents/document.js';
import { DocumentError } from '../src/errors.js';

describe('parseDocument', () => {
  it('reads one entry for each line and decodes its base64', () => {
    const document = parseDocument('config_json eyJhIjoxfQ==\nrestart_gateway MQ==\n');

    expect([...document.keys()]).toEqual(['config_json', 'restart_gateway']);
    expect(document.get('config_json')?.toString('utf-8')).toBe('{"a":1}');
    expect(document.get('restart_gateway')?.toString('utf-8')).toBe('1');
  });

  it('reads an entry with no value as empty, and skips blank lines', () => {
    const document = parseDocument('\nclear_account \n\n');

    expect(document.get('clear_account')?.length).toBe(0);
  });

  it('refuses a key with a character outside lowercase letters and underscores', () => {
    expect(() => parseDocument('../etc MQ==')).toThrow(DocumentError);
    expect(() => parseDocument('Key MQ==')).toThrow('malformed document entry: Key');
  });

  it.each(['not*base64', 'MQ=', 'MQ', 'M===', '=MQ=', 'MQ==MQ=='])('refuses the value %s, which is not base64', (value) => {
    expect(() => parseDocument(`config_json ${value}`)).toThrow("the document's config_json entry is not the base64");
  });

  it('reads an entry of several megabytes', () => {
    const value = Buffer.alloc(6 * 1024 * 1024, 'k');

    const document = parseDocument(`credential_bundle ${value.toString('base64')}`);

    expect(document.get('credential_bundle')?.equals(value)).toBe(true);
  });
});

describe('requireKnownEntries', () => {
  it('refuses an entry the document does not define', () => {
    const document = parseDocument('request_id YQ==\nsurprise YQ==');

    expect(() => {
      requireKnownEntries(document, new Set(['request_id']), 'forget-request');
    }).toThrow("this machine's doorway does not know the surprise entry of forget-request");
  });
});

describe('answers', () => {
  it('writes an answer as a prefixed base64 line, and a flag as 1 or 0', () => {
    expect(formatAnswer('HOME', '/root')).toBe('MNGR_LATCHKEY_HOME=L3Jvb3Q=');
    expect(formatFlagAnswer('HAS_CREDENTIAL_STORE', true)).toBe('MNGR_LATCHKEY_HAS_CREDENTIAL_STORE=MQ==');
    expect(formatFlagAnswer('HAS_CREDENTIAL_STORE', false)).toBe('MNGR_LATCHKEY_HAS_CREDENTIAL_STORE=MA==');
  });

  it('ends a completed answer with the done outcome', () => {
    expect(completedAnswer(['MNGR_LATCHKEY_HOME=L3Jvb3Q='])).toBe(
      'MNGR_LATCHKEY_HOME=L3Jvb3Q=\nMNGR_LATCHKEY_OUTCOME=DONE\n'
    );
    expect(completedAnswer([])).toBe('MNGR_LATCHKEY_OUTCOME=DONE\n');
  });

  it('ends a failed answer with the failed outcome, after one line that says why', () => {
    expect(failedAnswer('first\n  second')).toBe('Error: first second\nMNGR_LATCHKEY_OUTCOME=FAILED\n');
  });
});
