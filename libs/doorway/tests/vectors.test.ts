import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';

import { describe, expect, it } from 'vitest';

import { formatAnswer } from '../src/documents/document.js';
import {
  documentTextOf,
  makeMachineLayout,
  requestOverSocket,
  startMachine,
  VECTORS_DIRECTORY,
  type MachineLayout,
} from './support.js';

interface VectorCase {
  readonly name: string;
  readonly document: string;
  readonly entries: Readonly<Record<string, string>>;
  readonly document_text: string;
  readonly files_before: Readonly<Record<string, string>>;
  readonly files_after: Readonly<Record<string, string>>;
  readonly absent_after: readonly string[];
  readonly answers: Readonly<Record<string, string>>;
  readonly explanation: readonly string[];
  readonly outcome: string;
  readonly answer_text: string;
}

interface Vectors {
  readonly package_version: string;
  readonly home: string;
  readonly cases: readonly VectorCase[];
}

const VECTORS = JSON.parse(readFileSync(join(VECTORS_DIRECTORY, 'documents.json'), 'utf-8')) as Vectors;

/** Where a vector's path is on the machine of a test: `latchkey/` and `devices/` name the two directories. */
function resolveVectorPath(layout: MachineLayout, vectorPath: string): string {
  const separatorIndex = vectorPath.indexOf('/');
  const root = vectorPath.slice(0, separatorIndex);
  const rest = vectorPath.slice(separatorIndex + 1);
  if (root === 'latchkey') {
    return join(layout.latchkeyDirectory, rest);
  }
  if (root === 'devices') {
    return join(layout.configuration.devicesDirectory, rest);
  }
  throw new Error(`The vector path ${vectorPath} names neither latchkey/ nor devices/.`);
}

/** A test's machine reports its own temporary home; every vector's machine reports the same one. */
function withVectorHome(answerText: string): string {
  return answerText
    .split('\n')
    .map((line) => (line.startsWith('MNGR_LATCHKEY_HOME=') ? formatAnswer('HOME', VECTORS.home) : line))
    .join('\n');
}

function answerTextOf(vector: VectorCase): string {
  const lines = [
    ...Object.entries(vector.answers).map(([name, value]) => formatAnswer(name, value)),
    ...vector.explanation,
    `MNGR_LATCHKEY_OUTCOME=${vector.outcome}`,
  ];
  return lines.join('\n') + '\n';
}

describe('the vectors themselves', () => {
  it.each(VECTORS.cases)('$name: the two texts say what the fields beside them say', (vector) => {
    expect(vector.document_text).toBe(documentTextOf(vector.entries));
    expect(vector.answer_text).toBe(answerTextOf(vector));
  });

  it('names each case once', () => {
    const names = VECTORS.cases.map((vector) => vector.name);

    expect(new Set(names).size).toBe(names.length);
  });
});

describe('a machine answers each vector', () => {
  it.each(VECTORS.cases)('$name', async (vector) => {
    const layout = makeMachineLayout();
    expect(layout.configuration.packageVersion).toBe(VECTORS.package_version);
    await startMachine(layout);
    // A doorway gives a machine its key and its policy as it starts. A case's
    // files are what the machine holds when the document arrives, so they
    // take the place of what the start left once it is over.
    rmSync(layout.latchkeyDirectory, { recursive: true });
    mkdirSync(layout.latchkeyDirectory, { mode: 0o700 });
    for (const [vectorPath, content] of Object.entries(vector.files_before)) {
      const path = resolveVectorPath(layout, vectorPath);
      mkdirSync(dirname(path), { recursive: true });
      writeFileSync(path, content, { mode: 0o600 });
    }

    const answer = await requestOverSocket(layout.configuration.ownerSocketPath, {
      method: 'POST',
      path: `/doorway/v1/legacy/${vector.document}`,
      body: vector.document_text,
    });

    expect(answer.status).toBe(200);
    expect(withVectorHome(answer.body)).toBe(vector.answer_text);
    for (const [vectorPath, content] of Object.entries(vector.files_after)) {
      expect(readFileSync(resolveVectorPath(layout, vectorPath), 'utf-8'), vectorPath).toBe(content);
    }
    for (const vectorPath of vector.absent_after) {
      expect(existsSync(resolveVectorPath(layout, vectorPath)), vectorPath).toBe(false);
    }
  });
});
