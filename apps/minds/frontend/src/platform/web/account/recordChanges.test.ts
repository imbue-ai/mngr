// The record's write rules against record-write-cases.json, the cases the
// desktop's backend runs through its own implementation
// (imbue/minds/desktop_client/workspace_record_changes_test.py). The file is
// read as it is, with nothing here naming a case, an action or a field, so a
// case added for the other implementation runs here unchanged and shows what
// this one lacks.

import { describe, expect, it } from "vitest";
import { REWRITE_LIMIT } from "../../rebuiltWrite";
import casesDocument from "../../../../record-write-cases.json";
import type { JsonObject } from "../../result";
import { CLAIMED_ANSWER_KEY_LINE } from "../fakeConnector.testing";
import {
  RECORD_SECRETS_ACTION_KINDS,
  RecordChangeError,
  RecordConflictError,
  RecordPayloadTooNewError,
  RecordTooNewError,
  SUPPORTED_PAYLOAD_FORMAT,
  SUPPORTED_RECORD_FORMAT,
  UnknownRecordChangeError,
  applyRecordChange,
  applySecretsActions,
  isImbueCloudProviderKind,
  isRecordPartSealable,
  planRecordWrite,
} from "./recordChanges";
import type {
  AccountKeyState,
  RecordChange,
  RecordSecretsAction,
  RecordWrite,
  RecordWriteAnswer,
} from "./recordChanges";

interface StoredEntry {
  record: JsonObject;
  secrets: JsonObject | null;
}

interface RecordWriteCase {
  name: string;
  agent_id: string;
  stored: StoredEntry | null;
  change: { fields?: JsonObject; secrets?: { action: string }[] };
  refusals?: StoredEntry[];
  expect: unknown;
}

interface SealingCase {
  name: string;
  key_state: AccountKeyState;
  provider_kind: string;
  action: string;
  is_sealed: boolean;
}

interface CasesDocument {
  supported_record_format: number;
  supported_payload_format: number;
  rewrite_limit: number;
  cases: RecordWriteCase[];
  sealing_rule: { cases: SealingCase[] };
}

const CASES = casesDocument as unknown as CasesDocument;

// The more specific error comes first, as a payload that is too new is also
// a record that is.
const ERROR_NAME_BY_TYPE: readonly (readonly [
  new (...args: never[]) => Error,
  string,
])[] = [
  [RecordPayloadTooNewError, "PAYLOAD_TOO_NEW"],
  [RecordTooNewError, "RECORD_TOO_NEW"],
  [RecordConflictError, "CONFLICT"],
  [RecordChangeError, "INVALID_CHANGE"],
];

/** What the case's change wrote, in the shape of the case's `expect`. An
 * error the cases have no name for is thrown on, so the test fails with it. */
async function runCase(testCase: RecordWriteCase): Promise<unknown> {
  const refusals = [...(testCase.refusals ?? [])];
  const stored = testCase.stored;
  const secretsByRevision = new Map(
    [...refusals, ...(stored !== null ? [stored] : [])].map((entry) => [
      entry.record["revision"],
      entry.secrets,
    ]),
  );
  const accepted: RecordWrite[] = [];

  const readSecrets = (record: JsonObject): JsonObject | null => {
    const secrets = secretsByRevision.get(record["revision"]);
    if (secrets === undefined)
      throw new Error(
        `the case holds no record at revision ${String(record["revision"])}`,
      );
    return secrets;
  };
  const sendWrite = (write: RecordWrite): RecordWriteAnswer<JsonObject> => {
    const refusal = refusals.shift();
    if (refusal !== undefined)
      return { kind: "REFUSED", storedRecord: refusal.record };
    accepted.push(write);
    return { kind: "STORED", record: write.record };
  };

  let writeCount: number;
  try {
    const outcome = await applyRecordChange(
      testCase.agent_id,
      stored !== null ? stored.record : null,
      testCase.change as RecordChange,
      readSecrets,
      sendWrite,
    );
    writeCount = outcome.writeCount;
  } catch (error) {
    const named = ERROR_NAME_BY_TYPE.find(([type]) => error instanceof type);
    if (named === undefined) throw error;
    return { error: named[1] };
  }
  expect(writeCount).toBe(accepted.length);
  if (accepted.length === 0) return { written: null };
  const [write] = accepted;
  return {
    written: write.isSecretsNamed
      ? { record: write.record, secrets: write.secrets }
      : { record: write.record },
  };
}

function activeRecord(revision: number, extra: JsonObject = {}): JsonObject {
  return {
    host_id: "host-1",
    agent_id: "agent-1",
    display_name: "a",
    provider_kind: "lima",
    state: "active",
    revision,
    ...extra,
  };
}

describe("the shared cases of the record's write rules", () => {
  it("were written for the formats and the limit this build has", () => {
    expect(CASES.supported_record_format).toBe(SUPPORTED_RECORD_FORMAT);
    expect(CASES.supported_payload_format).toBe(SUPPORTED_PAYLOAD_FORMAT);
    expect(CASES.rewrite_limit).toBe(REWRITE_LIMIT);
  });

  it("use exactly the actions on the encrypted part that this build applies", () => {
    const actionsInCases = new Set(
      CASES.cases.flatMap((testCase) =>
        (testCase.change.secrets ?? []).map((action) => action.action),
      ),
    );

    expect([...actionsInCases].sort()).toEqual(
      [...RECORD_SECRETS_ACTION_KINDS].sort(),
    );
  });

  it.each(CASES.cases)("$name", async (testCase) => {
    expect(await runCase(testCase)).toStrictEqual(testCase.expect);
  });
});

describe("the shared cases of the sealing rule", () => {
  const SEALING_CASES = CASES.sealing_rule.cases;

  it.each(SEALING_CASES)("$name", (sealingCase) => {
    expect(
      isRecordPartSealable(sealingCase.key_state, sealingCase.provider_kind),
    ).toBe(sealingCase.is_sealed);
  });

  it("cover every action on both kinds of record in each state", () => {
    const covered = new Set(
      SEALING_CASES.map((sealingCase) =>
        [
          sealingCase.key_state,
          sealingCase.action,
          isImbueCloudProviderKind(sealingCase.provider_kind),
        ].join(" "),
      ),
    );
    const keyStates: AccountKeyState[] = ["DEFAULT", "PROTECTED"];

    expect([...covered].sort()).toEqual(
      keyStates
        .flatMap((keyState) =>
          RECORD_SECRETS_ACTION_KINDS.flatMap((action) =>
            [true, false].map((isImbueCloud) =>
              [keyState, action, isImbueCloud].join(" "),
            ),
          ),
        )
        .sort(),
    );
  });

  it.each([
    ["imbue_cloud", true],
    ["imbue_cloud_alice-example-com", true],
    ["imbue_cloudy", false],
    ["docker", false],
    ["", false],
  ])("reads the provider %j as Imbue Cloud: %j", (providerKind, expected) => {
    expect(isImbueCloudProviderKind(providerKind)).toBe(expected);
  });
});

describe("a change to a record", () => {
  it("names a field given null and not one given undefined", () => {
    const stored = activeRecord(2, { color: "#000001", device_label: "a" });

    const write = planRecordWrite("agent-1", stored, null, {
      fields: { color: null, device_label: undefined },
    });

    expect(write.record).toStrictEqual({
      agent_id: "agent-1",
      host_id: "host-1",
      display_name: "a",
      provider_kind: "lima",
      state: "active",
      revision: 3,
      color: null,
    });
  });

  it("leaves the stored secrets object itself unchanged", () => {
    const stored = {
      payload_format: 1,
      restic_env: "RESTIC_REPOSITORY=s3:old\n",
    };

    const result = applySecretsActions(stored, [
      {
        action: "SET_BACKUP_CREDENTIALS",
        restic_env: "RESTIC_REPOSITORY=s3:new\n",
      },
    ]);

    expect(result).toStrictEqual({
      payload_format: 1,
      restic_env: "RESTIC_REPOSITORY=s3:new\n",
      restic_env_archived: { "s3:old": "RESTIC_REPOSITORY=s3:old\n" },
    });
    expect(stored).toStrictEqual({
      payload_format: 1,
      restic_env: "RESTIC_REPOSITORY=s3:old\n",
    });
  });

  it("is never sent again as it was after a refusal: each request is built on the record the refusal answered", async () => {
    const answered = [5, 9].map((revision) =>
      activeRecord(revision, {
        display_name: "b",
        color: `#00000${revision}`,
      }),
    );
    const sent: RecordWrite[] = [];

    await applyRecordChange(
      "agent-1",
      activeRecord(2),
      { fields: { display_name: "renamed" } },
      () => null,
      (write) => {
        sent.push(write);
        return sent.length <= answered.length
          ? { kind: "REFUSED", storedRecord: answered[sent.length - 1] }
          : { kind: "STORED", record: write.record };
      },
    );

    expect(sent.map((write) => write.record["revision"])).toEqual([3, 6, 10]);
    expect(sent.every((write) => !("color" in write.record))).toBe(true);
  });

  it("names the stored record format in a write unless it is 1, which a request that leaves it out means", () => {
    const rename: RecordChange = { fields: { display_name: "b" } };

    const atFormatOne = planRecordWrite(
      "agent-1",
      activeRecord(2, { record_format: 1 }),
      null,
      rename,
    );
    // The connector refuses a write that names a lower format than it
    // stores, so any other stored format is sent back as it is.
    const atAnotherFormat = planRecordWrite(
      "agent-1",
      activeRecord(2, { record_format: 0 }),
      null,
      rename,
    );

    expect("record_format" in atFormatOne.record).toBe(false);
    expect(atAnotherFormat.record["record_format"]).toBe(0);
  });

  it("refuses an action this build has no rule for, and not as a change that is merely invalid", () => {
    const action = { action: "DO_SOMETHING_NEWER" } as unknown;

    expect(() =>
      applySecretsActions(null, [action as RecordSecretsAction]),
    ).toThrow(UnknownRecordChangeError);
    expect(() =>
      applySecretsActions(null, [action as RecordSecretsAction]),
    ).toThrow(/DO_SOMETHING_NEWER/);
    expect(new UnknownRecordChangeError("x") instanceof RecordChangeError).toBe(
      false,
    );
  });

  it("refuses a field that is no field of a record", () => {
    expect(() =>
      planRecordWrite("agent-1", activeRecord(2), null, {
        fields: { revision: 7 } as unknown as RecordChange["fields"],
      }),
    ).toThrow(UnknownRecordChangeError);
  });
});

describe("the key a workspace's doorway signs its answers with", () => {
  it("is set beside a member of the encrypted part that this build does not know", () => {
    const stored = {
      payload_format: 2,
      ssh_private_key: "KEY",
      a_field_of_a_later_client: { kept: true },
    };

    expect(
      applySecretsActions(stored, [
        {
          action: "SET_DOORWAY_ANSWER_KEY",
          doorway_answer_key: CLAIMED_ANSWER_KEY_LINE,
        },
      ]),
    ).toEqual({ ...stored, doorway_answer_key: CLAIMED_ANSWER_KEY_LINE });
  });

  it("is refused with a value of null, as with none", () => {
    expect(() =>
      applySecretsActions(null, [
        {
          action: "SET_DOORWAY_ANSWER_KEY",
          doorway_answer_key: null,
        } as unknown as RecordSecretsAction,
      ]),
    ).toThrow(RecordChangeError);
  });
});
