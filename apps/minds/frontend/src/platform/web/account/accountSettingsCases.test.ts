// The web's reading and writing of an account's settings document against
// account-settings-cases.json, the cases the desktop's backend runs through
// its own implementation
// (imbue/minds/desktop_client/account_settings_cases_test.py). The file is
// read as it is, with nothing here naming a case, so a case added for the
// other implementation runs here unchanged.

import { describe, expect, it } from "vitest";
import casesDocument from "../../../../account-settings-cases.json";
import type { AccountSettingsWrite } from "../../../models/accountSettings";
import type { JsonObject, RequestResult } from "../../result";
import { FakeClock, FakeConnector } from "../fakeConnector.testing";
import { createWebHeldSettings, initialUpdateSettingsOf } from "./heldSettings";
import { createWebSession } from "./session";
import {
  createWebSettingsDocument,
  DEFAULT_UPDATE_WINDOW,
  SUPPORTED_SETTINGS_FORMAT,
} from "./settingsDocument";
import type { WebSettingsDocument } from "./settingsDocument";

type Refusal =
  | "INVALID"
  | "EMPTY_WINDOW"
  | "SETTINGS_TOO_NEW"
  | "SETTINGS_UNREADABLE"
  | null;

interface ReadCase {
  name: string;
  stored: JsonObject | null;
  resolved: JsonObject;
}

interface WriteCase {
  name: string;
  stored: JsonObject | null;
  document_format?: number;
  change: JsonObject;
  expect: { refusal: Refusal; written: JsonObject | null; answer?: JsonObject };
}

interface HeldCase {
  name: string;
  stored: JsonObject | null;
  held: JsonObject;
  at_create: JsonObject | null;
}

const CASES = casesDocument as unknown as {
  supported_settings_format: number;
  default_update_window: number[];
  reads: ReadCase[];
  writes: WriteCase[];
  held: HeldCase[];
};

const KEY = "settings/default";
const REASONED_REFUSAL_STATUSES: Readonly<Record<string, number>> = {
  EMPTY_WINDOW: 400,
  SETTINGS_TOO_NEW: 409,
  SETTINGS_UNREADABLE: 409,
};

/** A connector that stores the case's document as another client wrote it,
 * and the web's settings over it. */
function holding(
  stored: JsonObject | null,
  documentFormat = 1,
): { connector: FakeConnector; settings: WebSettingsDocument } {
  const connector = new FakeConnector(new FakeClock());
  if (stored !== null)
    connector.documents.set(KEY, {
      kind: "settings",
      doc_id: "default",
      state: "active",
      revision: 3,
      document_format: documentFormat,
      metadata: stored,
    });
  return { connector, settings: createWebSettingsDocument(connector.fetcher) };
}

function storedMetadata(connector: FakeConnector): unknown {
  return connector.documents.get(KEY)?.["metadata"] ?? null;
}

/** A change's answer in the shape of a case's `refusal`. */
function refusalOf(result: RequestResult): Refusal {
  if (result.ok) return null;
  const reason = (result.body as JsonObject | null)?.["reason"];
  if (typeof reason === "string" && reason in REASONED_REFUSAL_STATUSES) {
    expect(result.status).toBe(REASONED_REFUSAL_STATUSES[reason]);
    return reason as Refusal;
  }
  expect(result.status).toBe(400);
  return "INVALID";
}

function named<Case extends { name: string }>(
  cases: Case[],
): (readonly [string, Case])[] {
  return cases.map((testCase) => [testCase.name, testCase] as const);
}

describe("the shared cases of an account's settings", () => {
  it("were written for the format and the defaults this build knows", () => {
    expect(CASES.supported_settings_format).toBe(SUPPORTED_SETTINGS_FORMAT);
    expect(CASES.default_update_window).toEqual([...DEFAULT_UPDATE_WINDOW]);
  });

  it("cover every way a change ends", () => {
    const refusals = new Set(
      CASES.writes.map((testCase) => testCase.expect.refusal),
    );
    expect(refusals).toEqual(
      new Set([
        null,
        "INVALID",
        "EMPTY_WINDOW",
        "SETTINGS_TOO_NEW",
        "SETTINGS_UNREADABLE",
      ]),
    );
  });

  describe("a stored document resolves as the case says", () => {
    it.each(named(CASES.reads))("%s", async (_name, testCase) => {
      const { settings } = holding(testCase.stored);

      expect(await settings.read()).toMatchObject({ ok: true });
      expect(await settings.read()).toHaveProperty("body", testCase.resolved);
    });
  });

  describe("a change is written or refused as the case says", () => {
    it.each(named(CASES.writes))("%s", async (_name, testCase) => {
      const { connector, settings } = holding(
        testCase.stored,
        testCase.document_format,
      );

      const result = await settings.put(
        "user-1",
        testCase.change as AccountSettingsWrite,
      );

      expect(refusalOf(result)).toBe(testCase.expect.refusal);
      if (testCase.expect.refusal === null) {
        expect(storedMetadata(connector)).toEqual(testCase.expect.written);
        expect(result).toHaveProperty("body", testCase.expect.answer);
      } else {
        expect(testCase.expect.written).toBeNull();
        expect(storedMetadata(connector)).toEqual(testCase.stored);
      }
    });
  });

  describe("a workspace holds what the case says", () => {
    it.each(named(CASES.held))("%s", async (_name, testCase) => {
      const { connector, settings } = holding(testCase.stored);
      const session = createWebSession(connector.fetcher);
      await session.read();
      const held = createWebHeldSettings({
        session,
        settings,
        connector: connector.fetcher,
        channel: () => "stable",
      });

      const source = await held.forWorkspace("agent-" + "c".repeat(32));
      const resolved = await settings.read();

      if (!source.ok || !resolved.ok)
        throw new Error("the account's settings could not be read");
      const { is_auto_update_enabled, window_start_hour, window_end_hour } =
        source.body;
      expect({
        is_auto_update_enabled,
        window_start_hour,
        window_end_hour,
      }).toEqual(testCase.held);
      expect(initialUpdateSettingsOf(resolved.body)).toEqual(
        testCase.at_create,
      );
    });
  });
});
