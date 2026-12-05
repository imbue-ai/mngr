// The web's writing of a record against record-rewrite-cases.json, the cases
// the desktop's backend runs through its own record store
// (imbue/minds/desktop_client/record_rewrite_cases_test.py). Each case is run
// through `applyChange` or `retire` over the web's fake connector, which
// holds a case's answers to the connector's own rule: a write is accepted
// only at the stored revision plus one, and a refusal answers the stored
// record. The account is one with a master password, whose key the client
// holds or does not. The file is read as it is, with nothing here naming a
// case.

import { describe, expect, it } from "vitest";
import { REWRITE_LIMIT } from "../../rebuiltWrite";
import casesDocument from "../../../../record-rewrite-cases.json";
import { connectorFailureOf } from "../../connector/failure";
import type { Fetcher, JsonObject } from "../../result";
import {
  FakeClock,
  FakeConnector,
  storedBundleOf,
} from "../fakeConnector.testing";
import {
  heldAccountKey,
  uncheckedSealingKey,
} from "../lifecycle/fakes.testing";
import {
  SUPPORTED_PAYLOAD_FORMAT,
  SUPPORTED_RECORD_FORMAT,
} from "./recordChanges";
import type { RecordChange } from "./recordChanges";
import {
  decryptRecordSecrets,
  encryptRecordSecrets,
  withoutSealedFor,
} from "./recordSecrets";
import { keyCheckOf } from "./secretbox";
import { createWebWorkspaceRecords } from "./workspaceRecords";
import type { RecordFailure, WebWorkspaceRecords } from "./workspaceRecords";

interface StoredEntry {
  record: JsonObject;
  secrets: JsonObject | null;
  is_sealed_under_another_key?: boolean;
}

type Answer = "accepted" | { refused_with: StoredEntry };

interface RecordRewriteCase {
  name: string;
  agent_id: string;
  read: StoredEntry | null;
  holds_key?: boolean;
  change?: RecordChange;
  retire?: boolean;
  answers?: Answer[];
  is_machine_leased?: boolean;
  expect: {
    writes: unknown[];
    retire_requests?: number;
    outcome: string;
    revision?: number;
  };
}

interface CasesDocument {
  supported_record_format: number;
  supported_payload_format: number;
  rewrite_limit: number;
  cases: RecordRewriteCase[];
}

const CASES = casesDocument as unknown as CasesDocument;
const DATA_KEY = Uint8Array.from({ length: 32 }, (_, i) => i);
const ANOTHER_KEY = new Uint8Array(32).fill(9);
const LEASE_ACTIVE_CODE = "lease_active";

/** A stored entry as the connector holds it, with its encrypted part sealed. */
async function wireOf(entry: StoredEntry): Promise<Record<string, unknown>> {
  const key = entry.is_sealed_under_another_key ? ANOTHER_KEY : DATA_KEY;
  return {
    ...entry.record,
    encrypted_secrets:
      entry.secrets === null
        ? null
        : await encryptRecordSecrets(key, entry.secrets),
  };
}

function writePathOf(workspaceId: string): string {
  return `/sync/records/by-workspace/${workspaceId}`;
}

/** A connector that holds the case's record, and at which another client
 * stores the record of each `refused_with` just before the write it answers
 * arrives. The fake's own rule is what then refuses or accepts the write. */
async function connectorOf(
  testCase: RecordRewriteCase,
): Promise<{ connector: FakeConnector; fetcher: Fetcher; answers: Answer[] }> {
  const connector = new FakeConnector(new FakeClock());
  connector.keyBundle = storedBundleOf(DATA_KEY);
  if (testCase.is_machine_leased)
    connector.addMachine("leased", { agent_id: testCase.agent_id });
  if (testCase.read !== null)
    connector.records.set(testCase.agent_id, await wireOf(testCase.read));
  else connector.records.delete(testCase.agent_id);
  const answers = [...(testCase.answers ?? [])];
  const fetcher: Fetcher = async (path, init) => {
    if (init?.method === "PUT" && path === writePathOf(testCase.agent_id)) {
      const answer = answers.shift();
      if (answer === undefined)
        throw new Error("the case holds no answer for another write");
      if (answer !== "accepted")
        connector.records.set(
          testCase.agent_id,
          await wireOf(answer.refused_with),
        );
    }
    return connector.fetcher(path, init);
  };
  return { connector, fetcher, answers };
}

function writeBodiesSentTo(
  connector: FakeConnector,
  workspaceId: string,
): JsonObject[] {
  return connector.sent
    .filter(
      (request) =>
        request.method === "PUT" && request.path === writePathOf(workspaceId),
    )
    .map((request) => request.body ?? {});
}

/** Every write the connector was sent, in the shape of a case's `writes`. */
async function writesSentTo(
  connector: FakeConnector,
  workspaceId: string,
): Promise<unknown[]> {
  return Promise.all(
    writeBodiesSentTo(connector, workspaceId).map(
      async ({
        encrypted_secrets: encrypted,
        sealing_key_check: _named,
        ...record
      }) =>
        // The record a sent part names is left out: the cases are of what a
        // write carries, and `secrets-encryption-cases.json` holds what a
        // part names.
        typeof encrypted === "string"
          ? {
              record,
              secrets: withoutSealedFor(
                await decryptRecordSecrets(DATA_KEY, encrypted),
              ),
            }
          : { record },
    ),
  );
}

/** Whether a write names the data key as the one its encrypted part is
 * sealed under, and names no key when it carries no part. */
function isNamingItsKeyExactlyWhenSealed(
  body: JsonObject,
  keyCheck: string,
): boolean {
  return typeof body["encrypted_secrets"] === "string"
    ? body["sealing_key_check"] === keyCheck
    : !Object.hasOwn(body, "sealing_key_check");
}

function outcomeOfFailure(failure: RecordFailure): string {
  if (failure.kind !== "REQUEST_FAILED") return failure.kind;
  return connectorFailureOf(failure.outcome).code === LEASE_ACTIVE_CODE
    ? "LEASE_ACTIVE"
    : failure.kind;
}

/** How the case's change, or its retire, ended. */
async function outcomeOf(
  records: WebWorkspaceRecords,
  testCase: RecordRewriteCase,
): Promise<{ outcome: string; revision?: number }> {
  if (testCase.retire) {
    const listed = await records.list();
    if (!listed.ok) throw new Error("the case's record could not be listed");
    const retired = await records.retire(listed.value[0]);
    return {
      outcome: retired.ok ? "RETIRED" : outcomeOfFailure(retired.failure),
    };
  }
  const applied = await records.applyChange(
    testCase.agent_id,
    testCase.change ?? {},
  );
  if (!applied.ok) return { outcome: outcomeOfFailure(applied.failure) };
  return {
    outcome: applied.value.isWritten ? "STORED" : "NOTHING_TO_WRITE",
    revision: applied.value.record.revision,
  };
}

/** What the case's exchange sent and how it ended, in the shape of the
 * case's `expect`. */
async function runCase(testCase: RecordRewriteCase): Promise<unknown> {
  const { connector, fetcher, answers } = await connectorOf(testCase);
  const key = testCase.holds_key === false ? null : DATA_KEY;
  const records = createWebWorkspaceRecords(
    fetcher,
    heldAccountKey(() => key, "PROTECTED"),
    uncheckedSealingKey(() => key, "PROTECTED"),
  );

  const ended = await outcomeOf(records, testCase);

  expect(answers).toEqual([]);
  const keyCheck = await keyCheckOf(DATA_KEY);
  expect(
    writeBodiesSentTo(connector, testCase.agent_id).filter(
      (body) => !isNamingItsKeyExactlyWhenSealed(body, keyCheck),
    ),
  ).toEqual([]);
  const retireRequests = connector
    .lines()
    .filter((line) => line.endsWith("/retire")).length;
  return {
    writes: await writesSentTo(connector, testCase.agent_id),
    ...(testCase.retire ? { retire_requests: retireRequests } : {}),
    ...ended,
  };
}

describe("the shared cases of the record's read-and-rewrite loop", () => {
  it("were written for the formats and the limit this build has", () => {
    expect(CASES.supported_record_format).toBe(SUPPORTED_RECORD_FORMAT);
    expect(CASES.supported_payload_format).toBe(SUPPORTED_PAYLOAD_FORMAT);
    expect(CASES.rewrite_limit).toBe(REWRITE_LIMIT);
  });

  it.each(CASES.cases)("$name", async (testCase) => {
    expect(await runCase(testCase)).toStrictEqual(testCase.expect);
  });
});
