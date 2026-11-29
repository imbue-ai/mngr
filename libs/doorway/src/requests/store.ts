import { randomUUID } from 'node:crypto';
import { existsSync, mkdirSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { basename, join } from 'node:path';

import { removeFileIfPresent, writeFileAtomically } from '../machine/files.js';
import {
  VERDICT_LISTING_HOURS,
  VERDICT_RETENTION_DAYS,
  type RequestKind,
  type RequestVerdictValue,
  type StoredRequestRecord,
  type StoredVerdictRecord,
} from '../operations/types.js';
import {
  compareText,
  isJsonObject,
  isStringArray,
  memberOf,
  parseJson,
  type JsonObject,
  type JsonValue,
} from '../policy/json.js';
import { isRequestId, REQUEST_KINDS } from './checks.js';

/**
 * The permission requests a doorway keeps: each pending one as a file in the
 * form the gateway's `permission_requests` extension keeps one, in the
 * directory that extension keeps its own in, and each answered one's verdict
 * as a file beside them.
 */

const REQUESTS_DIRECTORY_NAME = 'permission_requests';
// The form of a pending request. A form that cannot be read as this one gets a directory of its own.
const PENDING_FORM = 'v3';
const RESOLVED_SEGMENTS = ['resolved', 'v1'] as const;
const RECORD_FILE_SUFFIX = '.json';
const OWNER_ONLY_DIRECTORY_MODE = 0o700;
const MILLISECONDS_PER_HOUR = 60 * 60 * 1000;
const VERDICT_RETENTION_MILLISECONDS = VERDICT_RETENTION_DAYS * 24 * MILLISECONDS_PER_HOUR;
const VERDICT_LISTING_MILLISECONDS = VERDICT_LISTING_HOURS * MILLISECONDS_PER_HOUR;

function readJsonFile(path: string): JsonValue | undefined {
  let text: string;
  try {
    text = readFileSync(path, 'utf-8');
  } catch (error) {
    if (error instanceof Error && 'code' in error && error.code === 'ENOENT') {
      return undefined;
    }
    throw error;
  }
  try {
    return parseJson(text);
  } catch (error) {
    if (error instanceof SyntaxError) {
      return undefined;
    }
    throw error;
  }
}

function textOf(object: JsonObject, key: string): string | null {
  const value = memberOf(object, key);
  return typeof value === 'string' && value !== '' ? value : null;
}

function kindOf(value: JsonValue | undefined): RequestKind | null {
  return REQUEST_KINDS.find((kind) => kind === value) ?? null;
}

/**
 * The id a record holds, or null unless it is the id its file is named for.
 * Paths are built from a record's id, so one that names another file than
 * its own is no record.
 */
function requestIdOf(record: JsonObject, path: string): string | null {
  const requestId = textOf(record, 'request_id');
  return requestId !== null && isRequestId(requestId) && basename(path) === `${requestId}${RECORD_FILE_SUFFIX}`
    ? requestId
    : null;
}

/**
 * A pending request as its file holds it, or null for a file that is not
 * one, which is passed over: a stray file must not cost the others.
 */
function readRequestRecord(path: string): StoredRequestRecord | null {
  const parsed = readJsonFile(path);
  if (!isJsonObject(parsed)) {
    return null;
  }
  const requestId = requestIdOf(parsed, path);
  const agentId = textOf(parsed, 'agent_id');
  const rationale = textOf(parsed, 'rationale');
  const target = textOf(parsed, 'target');
  const kind = kindOf(memberOf(parsed, 'request_type'));
  const payload = memberOf(parsed, 'payload');
  const effect = memberOf(parsed, 'effect');
  if (
    requestId === null ||
    agentId === null ||
    rationale === null ||
    target === null ||
    kind === null ||
    !isJsonObject(payload) ||
    !isJsonObject(effect)
  ) {
    return null;
  }
  const devices = memberOf(parsed, 'devices');
  return {
    request_id: requestId,
    agent_id: agentId,
    rationale,
    request_type: kind,
    payload,
    target,
    effect,
    // A record from before the time was kept is as old as its file.
    created_at: textOf(parsed, 'created_at') ?? statSync(path).mtime.toISOString(),
    ...(devices === '*' || isStringArray(devices) ? { devices } : {}),
  };
}

function readVerdictRecord(path: string): StoredVerdictRecord | null {
  const parsed = readJsonFile(path);
  if (!isJsonObject(parsed)) {
    return null;
  }
  const requestId = requestIdOf(parsed, path);
  const agentId = textOf(parsed, 'agent_id');
  const kind = kindOf(memberOf(parsed, 'kind'));
  const verdict = memberOf(parsed, 'verdict');
  const resolvedAt = textOf(parsed, 'resolved_at');
  const target = textOf(parsed, 'target');
  if (
    requestId === null ||
    agentId === null ||
    kind === null ||
    (verdict !== 'GRANTED' && verdict !== 'DENIED') ||
    resolvedAt === null ||
    Number.isNaN(Date.parse(resolvedAt))
  ) {
    return null;
  }
  return {
    request_id: requestId,
    agent_id: agentId,
    kind,
    verdict,
    resolved_at: resolvedAt,
    ...(target === null ? {} : { target }),
  };
}

function listRecordFiles(directory: string): readonly string[] {
  if (!existsSync(directory)) {
    return [];
  }
  return readdirSync(directory, { withFileTypes: true })
    .filter((entry) => entry.isFile() && entry.name.endsWith(RECORD_FILE_SUFFIX) && !entry.name.startsWith('.'))
    .map((entry) => join(directory, entry.name));
}

export class RequestStore {
  private readonly pendingDirectory: string;
  private readonly resolvedDirectory: string;
  // CLEANUP: goes with the gateway's `permission_requests` extension, in phase 14 of
  // specs/web-desktop-consolidation. That extension removes a record when it
  // writes the grant of a request for a feature of the computer it runs on,
  // and the verdict is recorded here afterwards, from the record as it was
  // last read. A listing remembers only what its caller keeps: the same
  // directory holds the requests of machines with no doorway, which no
  // verdict recorded here ever takes out of this map.
  private readonly lastRead = new Map<string, StoredRequestRecord>();

  constructor(latchkeyDirectory: string) {
    this.pendingDirectory = join(latchkeyDirectory, REQUESTS_DIRECTORY_NAME, PENDING_FORM);
    this.resolvedDirectory = join(latchkeyDirectory, REQUESTS_DIRECTORY_NAME, ...RESOLVED_SEGMENTS);
  }

  /** An id no request this store keeps, or kept, has. */
  newRequestId(): string {
    let requestId = randomUUID().replaceAll('-', '');
    while (existsSync(this.pendingPathOf(requestId)) || existsSync(this.verdictPathOf(requestId))) {
      requestId = randomUUID().replaceAll('-', '');
    }
    return requestId;
  }

  readPending(requestId: string): StoredRequestRecord | null {
    if (!isRequestId(requestId)) {
      return null;
    }
    const record = readRequestRecord(this.pendingPathOf(requestId));
    if (record !== null) {
      this.lastRead.set(requestId, record);
    }
    return record;
  }

  /** A request this store read as pending and no longer keeps, as it was when it was last read. */
  recallRemoved(requestId: string): StoredRequestRecord | null {
    return existsSync(this.pendingPathOf(requestId)) ? null : (this.lastRead.get(requestId) ?? null);
  }

  /** Every pending request `isWanted` keeps that has no verdict, oldest first. */
  listPending(isWanted: (record: StoredRequestRecord) => boolean): readonly StoredRequestRecord[] {
    const records = listRecordFiles(this.pendingDirectory)
      .map(readRequestRecord)
      .filter((record) => record !== null)
      .filter(isWanted)
      // A request with a verdict whose file is still there is one whose removal was interrupted.
      .filter((record) => !existsSync(this.verdictPathOf(record.request_id)));
    records.forEach((record) => this.lastRead.set(record.request_id, record));
    return records.sort(
      (left, right) =>
        compareText(left.created_at, right.created_at) || compareText(left.request_id, right.request_id)
    );
  }

  writePending(record: StoredRequestRecord): void {
    mkdirSync(this.pendingDirectory, { recursive: true, mode: OWNER_ONLY_DIRECTORY_MODE });
    writeFileAtomically(this.pendingPathOf(record.request_id), `${JSON.stringify(record, null, 2)}\n`);
    this.lastRead.set(record.request_id, record);
  }

  /** Stop keeping a request as pending. A verdict it was given stays. */
  removePending(requestId: string): void {
    removeFileIfPresent(this.pendingPathOf(requestId));
    this.lastRead.delete(requestId);
  }

  readVerdict(requestId: string): StoredVerdictRecord | null {
    return isRequestId(requestId) ? readVerdictRecord(this.verdictPathOf(requestId)) : null;
  }

  /** The verdicts given in the time a list of requests looks back, oldest first. */
  listRecentVerdicts(now: Date): readonly StoredVerdictRecord[] {
    const earliest = now.getTime() - VERDICT_LISTING_MILLISECONDS;
    return listRecordFiles(this.resolvedDirectory)
      .map(readVerdictRecord)
      .filter((verdict) => verdict !== null)
      .filter((verdict) => Date.parse(verdict.resolved_at) >= earliest)
      .sort(
        (left, right) =>
          compareText(left.resolved_at, right.resolved_at) || compareText(left.request_id, right.request_id)
      );
  }

  writeVerdict(
    request: StoredRequestRecord,
    verdict: RequestVerdictValue,
    resolvedAt: Date
  ): StoredVerdictRecord {
    const record: StoredVerdictRecord = {
      request_id: request.request_id,
      agent_id: request.agent_id,
      kind: request.request_type,
      verdict,
      resolved_at: resolvedAt.toISOString(),
      target: request.target,
    };
    mkdirSync(this.resolvedDirectory, { recursive: true, mode: OWNER_ONLY_DIRECTORY_MODE });
    writeFileAtomically(this.verdictPathOf(record.request_id), `${JSON.stringify(record, null, 2)}\n`);
    return record;
  }

  /**
   * Remove every verdict older than a verdict is kept, and every pending
   * request whose verdict is kept: one whose removal was interrupted.
   */
  prune(now: Date): void {
    const earliest = now.getTime() - VERDICT_RETENTION_MILLISECONDS;
    for (const path of listRecordFiles(this.resolvedDirectory)) {
      const verdict = readVerdictRecord(path);
      if (verdict === null) {
        continue;
      }
      if (Date.parse(verdict.resolved_at) < earliest) {
        removeFileIfPresent(path);
      } else {
        this.removePending(verdict.request_id);
      }
    }
  }

  private pendingPathOf(requestId: string): string {
    return join(this.pendingDirectory, `${requestId}${RECORD_FILE_SUFFIX}`);
  }

  private verdictPathOf(requestId: string): string {
    return join(this.resolvedDirectory, `${requestId}${RECORD_FILE_SUFFIX}`);
  }
}
