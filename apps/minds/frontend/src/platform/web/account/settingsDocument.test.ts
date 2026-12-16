// The account's settings document as the tab reads and writes it, over a
// connector that keeps the real one's rule for a document's revision.

import { describe, expect, it } from "vitest";
import type { AccountSettingsWrite } from "../../../models/accountSettings";
import { FakeClock, FakeConnector } from "../fakeConnector.testing";
import {
  createWebSettingsDocument,
  DEFAULT_UPDATE_WINDOW,
  keybindingsOf,
  REPORTING_CHOICE_KEY,
  reportingChoiceOf,
  resolveAccountSettings,
} from "./settingsDocument";

const KEY = "settings/default";
const PUT = "PUT /sync/documents/settings/default";

function world() {
  const connector = new FakeConnector(new FakeClock());
  return { connector, settings: createWebSettingsDocument(connector.fetcher) };
}

describe("reading the account's settings", () => {
  it("answers each setting's default for an account that never chose", async () => {
    const { settings } = world();

    expect(await settings.read()).toMatchObject({
      ok: true,
      body: {
        settings_format: 1,
        update_window_start_hour: DEFAULT_UPDATE_WINDOW[0],
        update_window_end_hour: DEFAULT_UPDATE_WINDOW[1],
        auto_update_workspaces: false,
        auto_update_prompt_decision: null,
        notifications_enabled: true,
        keybindings: {},
      },
    });
  });

  it("answers what the document holds, the keybindings a workspace's apps read among it", () => {
    expect(
      resolveAccountSettings({
        settings_format: 1,
        update_window_start_hour: 22,
        update_window_end_hour: 4,
        auto_update_workspaces: true,
        auto_update_prompt_decision: "accepted",
        notifications_enabled: false,
        keybindings: { chat: { send: ["ctrl+enter"] } },
      }),
    ).toEqual({
      settings_format: 1,
      update_window_start_hour: 22,
      update_window_end_hour: 4,
      auto_update_workspaces: true,
      auto_update_prompt_decision: "accepted",
      notifications_enabled: false,
      keybindings: { chat: { send: ["ctrl+enter"] } },
    });
  });

  it("reads a window with one hour missing as that hour and the other's default", () => {
    expect(
      resolveAccountSettings({ update_window_start_hour: 9 }),
    ).toMatchObject({
      update_window_start_hour: 9,
      update_window_end_hour: DEFAULT_UPDATE_WINDOW[1],
    });
  });

  it("reads a document with keybindings of a shape it does not know as an account that never chose", () => {
    expect(keybindingsOf({ chat: { send: "ctrl+enter" } })).toBeNull();
    expect(keybindingsOf(["chat"])).toBeNull();
    expect(
      resolveAccountSettings({
        keybindings: { chat: { send: "ctrl+enter" } },
        auto_update_workspaces: true,
        update_window_start_hour: 9,
      }),
    ).toEqual(resolveAccountSettings(null));
  });

  it("writes no field a change sends as null, and refuses a change that names what is no setting of it", async () => {
    const { connector, settings } = world();

    await settings.put("user-1", {
      auto_update_workspaces: true,
      notifications_enabled: null,
    });
    const refused = await settings.put("user-1", {
      keybindings: {},
    } as AccountSettingsWrite);

    expect(connector.documents.get(KEY)?.["metadata"]).toEqual({
      auto_update_workspaces: true,
      settings_format: 1,
    });
    expect(refused).toMatchObject({
      ok: false,
      status: 400,
      body: { reason: "INVALID_CHANGE" },
    });
  });

  it("reads a deleted document as an account that never chose", async () => {
    const { connector, settings } = world();
    connector.documents.set(KEY, {
      kind: "settings",
      doc_id: "default",
      state: "deleted",
      revision: 4,
      metadata: { auto_update_workspaces: true },
    });

    expect(await settings.read()).toMatchObject({
      body: { auto_update_workspaces: false },
    });
  });
});

describe("changing the account's settings", () => {
  it("writes the account's first document with only the fields the change names", async () => {
    const { connector, settings } = world();

    const result = await settings.put("user-1", {
      auto_update_workspaces: true,
    });

    expect(result).toMatchObject({
      ok: true,
      body: { auto_update_workspaces: true, notifications_enabled: true },
    });
    expect(connector.documents.get(KEY)).toMatchObject({
      revision: 1,
      state: "active",
      metadata: { auto_update_workspaces: true, settings_format: 1 },
    });
    expect(
      Object.keys(
        connector.documents.get(KEY)?.["metadata"] as Record<string, unknown>,
      ).sort(),
    ).toEqual(["auto_update_workspaces", "settings_format"]);
  });

  it("keeps every field it does not name, a newer client's among them", async () => {
    const { connector, settings } = world();
    connector.documents.set(KEY, {
      kind: "settings",
      doc_id: "default",
      state: "active",
      revision: 2,
      document_format: 1,
      metadata: {
        settings_format: 1,
        keybindings: { chat: { send: ["ctrl+enter"] } },
        a_newer_setting: "kept",
      },
    });

    await settings.put("user-1", {
      update_window_start_hour: 1,
      update_window_end_hour: 3,
    });

    expect(connector.documents.get(KEY)).toMatchObject({
      revision: 3,
      metadata: {
        keybindings: { chat: { send: ["ctrl+enter"] } },
        a_newer_setting: "kept",
        update_window_start_hour: 1,
        update_window_end_hour: 3,
      },
    });
  });

  it("builds a refused write again on the document the refusal answered, keeping the other client's change", async () => {
    const { connector, settings } = world();
    await settings.put("user-1", { notifications_enabled: false });
    const stored = {
      ...connector.documents.get(KEY),
      revision: 5,
      metadata: { settings_format: 1, auto_update_workspaces: true },
    };
    // Another client writes between this one's read and its write.
    connector.answerNext(PUT, 409, {
      detail: {
        code: "revision_conflict",
        message: "revision conflict",
        stored,
      },
    });
    connector.documents.set(KEY, stored);

    const result = await settings.put("user-1", {
      notifications_enabled: true,
    });

    expect(result).toMatchObject({ ok: true });
    expect(connector.documents.get(KEY)).toMatchObject({
      revision: 6,
      metadata: { auto_update_workspaces: true, notifications_enabled: true },
    });
  });

  it("gives up after the write and three rebuilds on a document that keeps moving, and saves nothing", async () => {
    const { connector, settings } = world();
    await settings.put("user-1", { notifications_enabled: false });
    const first = connector.documents.get(KEY);
    for (let revision = 2; revision <= 6; revision++)
      connector.answerNext(PUT, 409, {
        detail: {
          code: "revision_conflict",
          message: "revision conflict",
          stored: { ...first, revision },
        },
      });
    const putsBefore = connector.lines().filter((line) => line === PUT).length;

    const result = await settings.put("user-1", {
      notifications_enabled: true,
    });

    expect(result).toMatchObject({
      ok: false,
      status: 409,
      body: { reason: "CONFLICT" },
    });
    expect(
      connector.lines().filter((line) => line === PUT).length - putsBefore,
    ).toBe(4);
    expect(connector.documents.get(KEY)).toEqual(first);
  });

  it("answers a refusal that names no stored document as the connector worded it, and writes no second time", async () => {
    const { connector, settings } = world();
    connector.answerNext(PUT, 409, {
      detail: {
        code: "revision_conflict",
        message: "revision conflict",
        stored: null,
      },
    });

    const result = await settings.put("user-1", {
      notifications_enabled: false,
    });

    expect(result).toMatchObject({ ok: false, status: 409 });
    expect(connector.lines().filter((line) => line === PUT)).toHaveLength(1);
    expect(connector.documents.has(KEY)).toBe(false);
  });

  it("refuses a window with one hour, one with an hour no day has, and one that opens and closes at the same hour, and sends nothing", async () => {
    const { connector, settings } = world();

    expect(
      await settings.put("user-1", { update_window_start_hour: 2 }),
    ).toMatchObject({
      ok: false,
      status: 400,
      body: { reason: "INVALID_WINDOW" },
    });
    for (const [start, end] of [
      [24, 5],
      [2, -1],
      [2.5, 5],
    ])
      expect(
        await settings.put("user-1", {
          update_window_start_hour: start,
          update_window_end_hour: end,
        }),
      ).toMatchObject({
        ok: false,
        status: 400,
        body: { reason: "INVALID_WINDOW" },
      });
    expect(
      await settings.put("user-1", {
        update_window_start_hour: 2,
        update_window_end_hour: 2,
      }),
    ).toMatchObject({
      ok: false,
      status: 400,
      body: { reason: "EMPTY_WINDOW" },
    });
    expect(connector.sent).toEqual([]);
  });

  it("writes nothing to a document a newer client saved", async () => {
    const { connector, settings } = world();
    connector.documents.set(KEY, {
      kind: "settings",
      doc_id: "default",
      state: "active",
      revision: 2,
      metadata: { settings_format: 2 },
    });

    const result = await settings.put("user-1", {
      notifications_enabled: false,
    });

    expect(result).toMatchObject({
      ok: false,
      status: 409,
      body: { reason: "SETTINGS_TOO_NEW" },
    });
    expect(connector.lines()).not.toContain(PUT);
  });

  it("writes nothing to a document whose own format a newer client raised, whatever its settings say", async () => {
    const { connector, settings } = world();
    connector.documents.set(KEY, {
      kind: "settings",
      doc_id: "default",
      state: "active",
      revision: 2,
      document_format: 2,
      metadata: { settings_format: 1 },
    });

    const result = await settings.put("user-1", {
      notifications_enabled: false,
    });

    // Sending the stored format back would pass the connector's lock on a
    // document only a newer client may write.
    expect(result).toMatchObject({
      ok: false,
      status: 409,
      body: { reason: "SETTINGS_TOO_NEW" },
    });
    expect(connector.lines()).not.toContain(PUT);
  });

  it("reads the connector's own refusal of a document's format as the same thing", async () => {
    const { connector, settings } = world();
    connector.answerNext(PUT, 409, {
      detail: {
        code: "document_format_too_new",
        message: "This document was written by a newer client.",
        stored: { document_format: 2 },
      },
    });

    const result = await settings.put("user-1", {
      notifications_enabled: false,
    });

    expect(result).toMatchObject({
      ok: false,
      status: 409,
      body: { reason: "SETTINGS_TOO_NEW" },
    });
    expect(connector.lines().filter((line) => line === PUT)).toHaveLength(1);
  });
});

describe("the account's answer on reporting its errors from the web", () => {
  function stored(metadata: Record<string, unknown>) {
    return {
      kind: "settings",
      doc_id: "default",
      state: "active",
      revision: 2,
      document_format: 1,
      metadata,
    };
  }

  it("reads no answer for an account that never gave one", async () => {
    const { connector, settings } = world();
    expect(await settings.readReportingChoice()).toMatchObject({
      ok: true,
      body: null,
    });

    connector.documents.set(KEY, stored({ auto_update_workspaces: true }));
    expect(await settings.readReportingChoice()).toMatchObject({ body: null });
  });

  it("reads the answer the document holds, and a value that is no answer as none", async () => {
    const { connector, settings } = world();

    connector.documents.set(KEY, stored({ [REPORTING_CHOICE_KEY]: true }));
    expect(await settings.readReportingChoice()).toMatchObject({ body: true });
    connector.documents.set(KEY, stored({ [REPORTING_CHOICE_KEY]: false }));
    expect(await settings.readReportingChoice()).toMatchObject({ body: false });

    expect(reportingChoiceOf({ [REPORTING_CHOICE_KEY]: "yes" })).toBeNull();
    expect(reportingChoiceOf({ [REPORTING_CHOICE_KEY]: 1 })).toBeNull();
    expect(reportingChoiceOf(null)).toBeNull();
  });

  it("stores the answer beside every other key, and answers it as stored", async () => {
    const { connector, settings } = world();
    connector.documents.set(
      KEY,
      stored({
        settings_format: 1,
        notifications_enabled: false,
        a_newer_setting: "kept",
      }),
    );

    const written = await settings.writeReportingChoice(true);

    expect(written).toMatchObject({ ok: true, body: true });
    expect(connector.documents.get(KEY)).toMatchObject({
      revision: 3,
      metadata: {
        settings_format: 1,
        notifications_enabled: false,
        a_newer_setting: "kept",
        [REPORTING_CHOICE_KEY]: true,
      },
    });
  });

  it("makes the document of an account that had none, holding the answer alone", async () => {
    const { connector, settings } = world();

    await settings.writeReportingChoice(false);

    expect(connector.documents.get(KEY)?.["metadata"]).toEqual({
      settings_format: 1,
      [REPORTING_CHOICE_KEY]: false,
    });
  });

  it("keeps the answer through a change to another setting", async () => {
    const { connector, settings } = world();
    await settings.writeReportingChoice(true);

    await settings.put("user-1", { notifications_enabled: false });

    expect(connector.documents.get(KEY)?.["metadata"]).toMatchObject({
      notifications_enabled: false,
      [REPORTING_CHOICE_KEY]: true,
    });
    // The answer is no part of what a change to the settings answers.
    expect(await settings.read()).not.toHaveProperty(
      `body.${REPORTING_CHOICE_KEY}`,
    );
  });

  it("builds a refused write of the answer again on the document another client left", async () => {
    const { connector, settings } = world();
    await settings.put("user-1", { notifications_enabled: false });
    const theirs = {
      ...connector.documents.get(KEY),
      revision: 5,
      metadata: { settings_format: 1, auto_update_workspaces: true },
    };
    connector.answerNext(PUT, 409, {
      detail: {
        code: "revision_conflict",
        message: "revision conflict",
        stored: theirs,
      },
    });
    connector.documents.set(KEY, theirs);

    expect(await settings.writeReportingChoice(false)).toMatchObject({
      ok: true,
      body: false,
    });
    expect(connector.documents.get(KEY)?.["metadata"]).toEqual({
      settings_format: 1,
      auto_update_workspaces: true,
      [REPORTING_CHOICE_KEY]: false,
    });
  });

  it("tells what it learns of the answer, with when: a read by when it was begun, a write by when it was answered", async () => {
    const clock = new FakeClock();
    const connector = new FakeConnector(clock);
    const learned: [boolean | null, number][] = [];
    const settings = createWebSettingsDocument(connector.fetcher, {
      now: clock.now,
      onReportingChoiceLearned: (choice, asOfMs) =>
        learned.push([choice, asOfMs]),
    });
    const start = clock.now();

    await settings.read();
    await clock.advance(1_000);
    await settings.writeReportingChoice(true);
    await clock.advance(1_000);
    await settings.put("user-1", { notifications_enabled: false });

    expect(learned).toEqual([
      // The read of the settings.
      [null, start],
      // The read a write begins with, and the write's answer.
      [null, start + 1_000],
      [true, start + 1_000],
      [true, start + 2_000],
      [true, start + 2_000],
    ]);
  });

  it("learns nothing from a read the connector did not answer", async () => {
    const connector = new FakeConnector(new FakeClock());
    const learned: unknown[] = [];
    const settings = createWebSettingsDocument(connector.fetcher, {
      onReportingChoiceLearned: (choice) => learned.push(choice),
    });
    connector.answerNext("GET /sync/documents/settings", 502, {
      detail: "Bad gateway",
    });

    expect(await settings.readReportingChoice()).toMatchObject({ ok: false });
    expect(learned).toEqual([]);
  });
});
