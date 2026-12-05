// The web's writing of an account's settings document against
// document-rewrite-cases.json, the exchanges with the connector that the
// desktop's backend runs through its own implementation
// (imbue/minds/desktop_client/document_rewrite_cases_test.py). The file is
// read as it is, with nothing here naming a case, so a case added for the
// other implementation runs here unchanged.

import { describe, expect, it } from "vitest";
import casesDocument from "../../../../document-rewrite-cases.json";
import type { AccountSettingsWrite } from "../../../models/accountSettings";
import { REWRITE_LIMIT } from "../../rebuiltWrite";
import type { Fetcher, JsonObject, RequestResult } from "../../result";
import { FakeClock, FakeConnector } from "../fakeConnector.testing";
import {
  createWebSettingsDocument,
  SUPPORTED_SETTINGS_FORMAT,
} from "./settingsDocument";

interface StoredEntry {
  revision: number;
  metadata: JsonObject;
  document_format?: number;
}

type Answer = "accepted" | { refused_with: StoredEntry };

type Outcome = "STORED" | "NOTHING_TO_WRITE" | "CONFLICT" | "SETTINGS_TOO_NEW";

interface DocumentRewriteCase {
  name: string;
  read: StoredEntry | null;
  change: JsonObject;
  answers: Answer[];
  expect: { writes: StoredEntry[]; outcome: Outcome; stored: StoredEntry };
}

const CASES = casesDocument as unknown as {
  supported_settings_format: number;
  supported_document_format: number;
  rewrite_limit: number;
  cases: DocumentRewriteCase[];
};

const KEY = "settings/default";
const WRITE_PATH = "/sync/documents/settings/default";

/** A stored entry of a case as the connector holds it. */
function wireOf(entry: StoredEntry): JsonObject {
  return {
    kind: "settings",
    doc_id: "default",
    state: "active",
    revision: entry.revision,
    document_format: entry.document_format ?? 1,
    metadata: entry.metadata,
  };
}

/** A document as the connector holds it, or was sent it, in the shape of a
 * case's entries. */
function entryOf(wire: JsonObject): StoredEntry {
  const entry = {
    revision: wire["revision"] as number,
    metadata: wire["metadata"] as JsonObject,
  };
  const format = (wire["document_format"] as number | undefined) ?? 1;
  return format === 1 ? entry : { ...entry, document_format: format };
}

/** A connector that holds the case's document, and at which another client
 * stores the document of each `refused_with` just before the write it
 * answers arrives. The fake's own rule is what then refuses or accepts the
 * write. */
function connectorOf(testCase: DocumentRewriteCase): {
  connector: FakeConnector;
  fetcher: Fetcher;
  answers: Answer[];
  isLastWriteAccepted: () => boolean;
} {
  const connector = new FakeConnector(new FakeClock());
  if (testCase.read !== null)
    connector.documents.set(KEY, wireOf(testCase.read));
  const answers = [...testCase.answers];
  let lastAnswer: Answer | null = null;
  const fetcher: Fetcher = async (path, init) => {
    if (init?.method === "PUT" && path === WRITE_PATH) {
      const answer = answers.shift();
      if (answer === undefined)
        throw new Error("the case holds no answer for another write");
      if (answer !== "accepted")
        connector.documents.set(KEY, wireOf(answer.refused_with));
      lastAnswer = answer;
    }
    return connector.fetcher(path, init);
  };
  return {
    connector,
    fetcher,
    answers,
    isLastWriteAccepted: () => lastAnswer === "accepted",
  };
}

/** Every write the connector was sent, in the shape of a case's `writes`. A
 * write is of the document format this build writes, which is 1. */
function writesSentTo(connector: FakeConnector): StoredEntry[] {
  return connector.sent
    .filter(
      (request) => request.method === "PUT" && request.path === WRITE_PATH,
    )
    .map((request) => entryOf(request.body ?? {}));
}

/** The fields of a stored document that a saved change answers back as
 * they are: every setting the cases name, without a field no client knows. */
function withoutKeysNoSettingNames(metadata: JsonObject): JsonObject {
  const { from_a_later_client: _unknown, ...settings } = metadata;
  return settings;
}

/** How a change ended, in the words of a case's `outcome`. The page is
 * answered a saved change both when its last write was accepted and when a
 * document a refusal answered already held it. */
function outcomeOf(
  result: RequestResult,
  isLastWriteAccepted: boolean,
): Outcome {
  if (result.ok) return isLastWriteAccepted ? "STORED" : "NOTHING_TO_WRITE";
  const reason = (result.body as JsonObject | null)?.["reason"];
  if (reason === "CONFLICT" || reason === "SETTINGS_TOO_NEW") return reason;
  throw new Error(`the change ended in a way no case names: ${String(reason)}`);
}

describe("the shared cases of writing an account's settings document", () => {
  it("were written for the formats and the limit this build has", () => {
    expect(CASES.supported_settings_format).toBe(SUPPORTED_SETTINGS_FORMAT);
    expect(CASES.supported_document_format).toBe(1);
    expect(CASES.rewrite_limit).toBe(REWRITE_LIMIT);
  });

  it("cover every way an exchange ends", () => {
    expect(
      new Set(CASES.cases.map((testCase) => testCase.expect.outcome)),
    ).toEqual(
      new Set(["STORED", "NOTHING_TO_WRITE", "CONFLICT", "SETTINGS_TOO_NEW"]),
    );
  });

  it.each(CASES.cases.map((testCase) => [testCase.name, testCase] as const))(
    "%s",
    async (_name, testCase) => {
      const { connector, fetcher, answers, isLastWriteAccepted } =
        connectorOf(testCase);
      const settings = createWebSettingsDocument(fetcher);

      const result = await settings.put(
        "user-1",
        testCase.change as AccountSettingsWrite,
      );

      expect(writesSentTo(connector)).toEqual(testCase.expect.writes);
      expect(answers).toEqual([]);
      const stored = connector.documents.get(KEY);
      expect(stored === undefined ? null : entryOf(stored)).toEqual(
        testCase.expect.stored,
      );
      expect(outcomeOf(result, isLastWriteAccepted())).toBe(
        testCase.expect.outcome,
      );
      if (result.ok)
        expect(result.body).toMatchObject(
          withoutKeysNoSettingNames(testCase.expect.stored.metadata),
        );
    },
  );
});
