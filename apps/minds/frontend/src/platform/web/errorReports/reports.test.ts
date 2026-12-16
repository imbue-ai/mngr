// What the web answers about a report, how an account's answer is read and
// changed, and when an account that never answered is asked, over the fake
// connector, a storage two tabs share and a clock the test moves.

import { describe, expect, it } from "vitest";
import { createWebSession } from "../account/session";
import {
  REPORTING_CHOICE_KEY,
  createWebSettingsDocument,
} from "../account/settingsDocument";
import {
  FakeClock,
  FakeConnector,
  OWNER_USER_ID,
} from "../fakeConnector.testing";
import { BROWSER_ID_KEY } from "./browserId";
import { SharedStorage } from "./browserStorage.testing";
import { CHOICE_FRESH_FOR_MS, createChoiceRecord } from "./choiceRecord";
import type { BuiltReporting } from "./destination";
import { createReportingQuestion } from "./question";
import {
  createWebErrorReports,
  createWebReportingChoice,
  keepingWhatIsLearned,
  settleOwedRefusal,
} from "./reports";

const BUILT: BuiltReporting = {
  dsn: "https://key@ingest.example/7",
  environment: "development",
};
const ME = "GET /accounts/api/me";
const DOCUMENTS = "GET /sync/documents/settings";
const PUT = "PUT /sync/documents/settings/default";

/** A browser signed in to the fake connector. */
class Browser {
  readonly clock: FakeClock;
  readonly connector: FakeConnector;
  readonly storage: SharedStorage;

  constructor(
    clock = new FakeClock(),
    connector = new FakeConnector(clock),
    storage = new SharedStorage(),
  ) {
    this.clock = clock;
    this.connector = connector;
    this.storage = storage;
  }

  /** The account's stored answer, put in place as another client wrote it. */
  store(answer: boolean | null): void {
    const held = this.connector.documents.get("settings/default");
    this.connector.documents.set("settings/default", {
      kind: "settings",
      doc_id: "default",
      state: "active",
      document_format: 1,
      revision: Number(held?.["revision"] ?? 0) + 1,
      metadata: {
        settings_format: 1,
        ...(answer === null ? {} : { [REPORTING_CHOICE_KEY]: answer }),
      },
    });
  }

  /** One tab of the browser. */
  tab(options: { built?: BuiltReporting | null; search?: string } = {}) {
    const session = createWebSession(this.connector.fetcher);
    const record = createChoiceRecord({
      ...this.storage.tab(),
      now: this.clock.now,
    });
    const question = createReportingQuestion({ record, session });
    const settings = createWebSettingsDocument(this.connector.fetcher, {
      now: this.clock.now,
      onReportingChoiceLearned: keepingWhatIsLearned(
        record,
        session.accountId,
        question,
      ),
    });
    const tabStorage = this.storage.tab().storage;
    return {
      session,
      record,
      reports: createWebErrorReports({
        built: options.built === undefined ? BUILT : options.built,
        deployId: "deploy-3",
        session,
        settings,
        record,
        question,
        storage: tabStorage,
        now: this.clock.now,
        search: () => options.search ?? "",
      }),
      choice: createWebReportingChoice({ session, settings, record, question }),
      settleOwedRefusal: (accountId: string) =>
        settleOwedRefusal({ settings, record }, accountId),
    };
  }

  /** How many requests of `line` were sent. */
  count(line: string): number {
    return this.connector.lines().filter((sent) => sent === line).length;
  }
}

type Tab = ReturnType<Browser["tab"]>;

/** A tab whose page has a failure that waits on the answer of an account
 * that never gave one: who the tab then asks, and what the wait comes to. */
async function tabWithFailureWaiting(tab: Tab) {
  await tab.session.read();
  const asked: (string | null)[] = [];
  tab.choice.onAsked((accountId) => asked.push(accountId));
  const answer = await tab.reports.ask();
  if (answer.kind !== "UNANSWERED") throw new Error(`answered ${answer.kind}`);
  const askedBefore = [...asked];
  const waiting = answer.whenAnswered();
  return { asked, askedBefore, waiting };
}

describe("createWebErrorReports", () => {
  it("sends a report of an account that said yes, to where the build names", async () => {
    const browser = new Browser();
    browser.store(true);

    const answer = await browser.tab().reports.ask();

    expect(answer).toEqual({
      kind: "SEND",
      destination: {
        dsn: BUILT.dsn,
        environment: "development",
        release: "minds-web@deploy-3",
        client: "web",
        userId: expect.stringMatching(/^[0-9a-f]{32}$/),
        tags: {},
      },
    });
  });

  it("drops a report of an account that said no", async () => {
    const browser = new Browser();
    browser.store(false);

    expect(await browser.tab().reports.ask()).toEqual({ kind: "DROP" });
  });

  it("says of an account that never answered that it has not, names the project a report would be for, and makes the browser no id", async () => {
    const browser = new Browser();

    expect(await browser.tab().reports.ask()).toEqual({
      kind: "UNANSWERED",
      project: {
        dsn: BUILT.dsn,
        environment: "development",
        release: "minds-web@deploy-3",
      },
      whenAnswered: expect.any(Function),
    });
    expect(browser.storage.getItem(BROWSER_ID_KEY)).toBeNull();
  });

  it("asks the account once a failure waits on its answer, and may send once the tab has stored a yes", async () => {
    const browser = new Browser();
    const tab = browser.tab();
    const { asked, askedBefore, waiting } = await tabWithFailureWaiting(tab);
    // Finding the choice unmade asks nobody: only a failure that waits does.
    expect(askedBefore).toEqual([null]);
    expect(asked).toEqual([null, OWNER_USER_ID]);

    await tab.choice.write(OWNER_USER_ID, true);

    expect(await waiting).toBe(true);
    expect(asked).toEqual([null, OWNER_USER_ID, null]);
    expect(await tab.reports.ask()).toMatchObject({ kind: "SEND" });
  });

  it("ends the wait once the tab has stored a no, and drops what waited", async () => {
    const browser = new Browser();
    const tab = browser.tab();
    const { waiting } = await tabWithFailureWaiting(tab);

    await tab.choice.write(OWNER_USER_ID, false);

    expect(await waiting).toBe(true);
    expect(await tab.reports.ask()).toEqual({ kind: "DROP" });
  });

  it("goes on asking while an answer could not be stored", async () => {
    const browser = new Browser();
    const tab = browser.tab();
    const { asked, waiting } = await tabWithFailureWaiting(tab);
    browser.connector.answerNext(PUT, 502, { detail: "Bad gateway" });

    expect(await tab.choice.write(OWNER_USER_ID, true)).toMatchObject({
      ok: false,
    });
    expect(asked).toEqual([null, OWNER_USER_ID]);

    await tab.choice.write(OWNER_USER_ID, true);
    expect(await waiting).toBe(true);
  });

  it("may send what waited as soon as a yes is stored, though a no asked for just before was not", async () => {
    const browser = new Browser();
    const tab = browser.tab();
    const { waiting } = await tabWithFailureWaiting(tab);
    // As the reporter does: asked again the moment the wait is over.
    const afterTheWait = waiting.then(() => tab.reports.ask());
    browser.connector.answerNext(PUT, 502, { detail: "Bad gateway" });
    await tab.choice.write(OWNER_USER_ID, false);

    await tab.choice.write(OWNER_USER_ID, true);

    expect(await afterTheWait).toMatchObject({ kind: "SEND" });
  });

  it("takes the answer the account gave in another tab of the browser", async () => {
    const browser = new Browser();
    const first = browser.tab();
    const second = browser.tab();
    await second.session.read();
    const { asked, waiting } = await tabWithFailureWaiting(first);

    await second.choice.write(OWNER_USER_ID, true);

    expect(await waiting).toBe(true);
    expect(asked).toEqual([null, OWNER_USER_ID, null]);
  });

  it("takes the answer the account gave in another browser, once the tab reads it", async () => {
    const browser = new Browser();
    const tab = browser.tab();
    const { waiting } = await tabWithFailureWaiting(tab);

    browser.store(false);
    await tab.choice.read(OWNER_USER_ID);

    expect(await waiting).toBe(true);
    expect(await tab.reports.ask()).toEqual({ kind: "DROP" });
  });

  it("tells a failure that waits that nobody is left to answer, once the browser is signed out", async () => {
    const browser = new Browser();
    const tab = browser.tab();
    const { asked, waiting } = await tabWithFailureWaiting(tab);

    browser.connector.isSignedIn = false;
    await tab.session.read();

    expect(await waiting).toBe(false);
    expect(asked).toEqual([null, OWNER_USER_ID, null]);
  });

  it("drops every report of a build that names no destination, and asks nothing", async () => {
    const browser = new Browser();
    browser.store(true);

    expect(await browser.tab({ built: null }).reports.ask()).toEqual({
      kind: "DROP",
    });
    expect(browser.connector.lines()).toEqual([]);
  });

  it("drops a report while nobody is signed in", async () => {
    const browser = new Browser();
    browser.store(true);
    browser.connector.isSignedIn = false;

    expect(await browser.tab().reports.ask()).toEqual({ kind: "DROP" });
    expect(browser.count(DOCUMENTS)).toBe(0);
  });

  it("cannot say while the connector does not say who is signed in, or what the account answered", async () => {
    const browser = new Browser();
    browser.store(true);
    const tab = browser.tab();

    browser.connector.dropNext(ME);
    expect(await tab.reports.ask()).toEqual({ kind: "UNKNOWN" });

    browser.connector.answerNext(DOCUMENTS, 502, { detail: "Bad gateway" });
    expect(await tab.reports.ask()).toEqual({ kind: "UNKNOWN" });

    expect(await tab.reports.ask()).toMatchObject({ kind: "SEND" });
  });

  it("acts for a minute on what the browser learned, then reads the stored answer again", async () => {
    const browser = new Browser();
    browser.store(true);
    const tab = browser.tab();

    await tab.reports.ask();
    await browser.clock.advance(CHOICE_FRESH_FOR_MS);
    expect(await tab.reports.ask()).toMatchObject({ kind: "SEND" });
    expect(browser.count(DOCUMENTS)).toBe(1);

    // The account says no in another browser.
    browser.store(false);
    await browser.clock.advance(1);
    expect(await tab.reports.ask()).toEqual({ kind: "DROP" });
    expect(browser.count(DOCUMENTS)).toBe(2);
  });

  it("acts in one tab on what another tab of the browser learned", async () => {
    const browser = new Browser();
    browser.store(true);
    const first = browser.tab();
    const second = browser.tab();
    await first.session.read();
    await second.session.read();

    await first.reports.ask();
    expect(await second.reports.ask()).toMatchObject({ kind: "SEND" });

    expect(browser.count(DOCUMENTS)).toBe(1);
  });

  it("sends nothing on an answer whose read took longer than a minute", async () => {
    const browser = new Browser();
    browser.store(true);
    const tab = browser.tab();
    await tab.session.read();
    const release = browser.connector.holdNext(DOCUMENTS);

    const asked = tab.reports.ask();
    await browser.clock.advance(CHOICE_FRESH_FOR_MS + 1);
    release();

    expect(await asked).toEqual({ kind: "UNKNOWN" });
  });

  it("gives every report of a browser one id, and another browser another", async () => {
    const browser = new Browser();
    browser.store(true);
    const idOf = async (tab: ReturnType<Browser["tab"]>): Promise<string> => {
      const answer = await tab.reports.ask();
      if (answer.kind !== "SEND") throw new Error(`answered ${answer.kind}`);
      return answer.destination.userId;
    };

    const first = await idOf(browser.tab());
    expect(await idOf(browser.tab())).toBe(first);
    expect(browser.storage.getItem(BROWSER_ID_KEY)).toBe(first);

    const other = new Browser(browser.clock, browser.connector);
    expect(await idOf(other.tab())).not.toBe(first);
  });

  it("drops every report of a browser that keeps nothing for the page", async () => {
    const browser = new Browser();
    browser.store(true);
    browser.storage.isFull = true;

    expect(await browser.tab().reports.ask()).toEqual({ kind: "DROP" });
  });

  it("raises its probe on a development build alone, from a marker cut to what is safe", () => {
    const browser = new Browser();
    const markerOf = (search: string, built: BuiltReporting | null = BUILT) =>
      browser.tab({ search, built }).reports.probeMarker();

    expect(markerOf("?reporting-probe=probe-123abc")).toBe("probe-123abc");
    expect(markerOf("?tab=accounts&reporting-probe=a%20b<script>c")).toBe(
      "abscriptc",
    );
    expect(markerOf(`?reporting-probe=${"m".repeat(100)}`)).toBe(
      "m".repeat(64),
    );
    expect(markerOf("")).toBeNull();
    expect(markerOf("?reporting-probe=")).toBeNull();
    expect(markerOf("?reporting-probe=!!!")).toBeNull();
    for (const environment of ["production", "staging"])
      expect(
        markerOf("?reporting-probe=probe-1", { ...BUILT, environment }),
      ).toBeNull();
    expect(markerOf("?reporting-probe=probe-1", null)).toBeNull();
  });
});

describe("createWebReportingChoice", () => {
  it("reads the account's stored answer, which the browser then holds", async () => {
    const browser = new Browser();
    browser.store(true);
    const tab = browser.tab();
    await tab.session.read();

    expect(await tab.choice.read(OWNER_USER_ID)).toMatchObject({
      ok: true,
      body: true,
    });
    expect(tab.record.fresh(OWNER_USER_ID)).toEqual({ answer: true });
  });

  it("holds a no in every tab from the moment it is asked for, before the connector has stored it", async () => {
    const browser = new Browser();
    browser.store(true);
    const first = browser.tab();
    const second = browser.tab();
    await first.session.read();
    await second.session.read();
    await second.reports.ask();
    const release = browser.connector.holdNext(PUT);

    const written = first.choice.write(OWNER_USER_ID, false);
    await browser.clock.advance(0);

    expect(await first.reports.ask()).toEqual({ kind: "DROP" });
    expect(await second.reports.ask()).toEqual({ kind: "DROP" });

    release();
    expect(await written).toMatchObject({ ok: true, body: false });
    await browser.clock.advance(CHOICE_FRESH_FOR_MS + 1);
    expect(await second.reports.ask()).toEqual({ kind: "DROP" });
  });

  it("holds a no through a read that was begun before the connector stored it", async () => {
    const browser = new Browser();
    browser.store(true);
    const first = browser.tab();
    const second = browser.tab();
    await first.session.read();
    await second.session.read();
    // The other tab's read reaches the connector while it still stores the
    // yes, and is slow to return.
    const releaseRead = browser.connector.holdNext(DOCUMENTS);
    const read = second.choice.read(OWNER_USER_ID);
    await browser.clock.advance(10);

    await first.choice.write(OWNER_USER_ID, false);
    await browser.clock.advance(10);
    releaseRead();

    expect(await read).toMatchObject({ body: true });
    expect(second.record.fresh(OWNER_USER_ID)).toEqual({ answer: false });
    expect(await second.reports.ask()).toEqual({ kind: "DROP" });
  });

  it("acts on a yes only once the connector has stored it", async () => {
    const browser = new Browser();
    browser.store(false);
    const tab = browser.tab();
    await tab.session.read();
    await tab.reports.ask();
    const release = browser.connector.holdNext(PUT);

    const written = tab.choice.write(OWNER_USER_ID, true);
    await browser.clock.advance(0);
    expect(await tab.reports.ask()).toEqual({ kind: "DROP" });

    release();
    expect(await written).toMatchObject({ ok: true, body: true });
    expect(await tab.reports.ask()).toMatchObject({ kind: "SEND" });
  });

  it("lets a yes that follows a no take effect as soon as it is stored", async () => {
    const browser = new Browser();
    browser.store(true);
    const tab = browser.tab();
    await tab.session.read();

    await tab.choice.write(OWNER_USER_ID, false);
    await tab.choice.write(OWNER_USER_ID, true);

    expect(await tab.reports.ask()).toMatchObject({ kind: "SEND" });
  });

  it("ends a no that was not stored as soon as a yes is asked for", async () => {
    const browser = new Browser();
    browser.store(true);
    const tab = browser.tab();
    await tab.session.read();
    browser.connector.answerNext(PUT, 502, { detail: "Bad gateway" });
    await tab.choice.write(OWNER_USER_ID, false);
    expect(tab.record.isRefused(OWNER_USER_ID)).toBe(true);
    const release = browser.connector.holdNext(PUT);

    const written = tab.choice.write(OWNER_USER_ID, true);
    await browser.clock.advance(0);

    expect(tab.record.isRefused(OWNER_USER_ID)).toBe(false);
    release();
    await written;
  });

  it("holds a no the connector did not store for a minute, then goes by what is stored", async () => {
    const browser = new Browser();
    browser.store(true);
    const tab = browser.tab();
    await tab.session.read();
    browser.connector.answerNext(PUT, 502, { detail: "Bad gateway" });

    expect(await tab.choice.write(OWNER_USER_ID, false)).toMatchObject({
      ok: false,
      status: 502,
    });

    expect(await tab.reports.ask()).toEqual({ kind: "DROP" });
    await browser.clock.advance(CHOICE_FRESH_FOR_MS + 1);
    expect(await tab.reports.ask()).toMatchObject({ kind: "SEND" });
  });

  it("stores a no whose write was never answered when the browser next opens the account, and holds it until then", async () => {
    const browser = new Browser();
    browser.store(true);
    const closed = browser.tab();
    await closed.session.read();
    // The tab is closed before the connector has answered: its write is
    // never heard of again.
    browser.connector.holdNext(DOCUMENTS);
    void closed.choice.write(OWNER_USER_ID, false);
    await browser.clock.advance(2 * CHOICE_FRESH_FOR_MS);

    const reopened = browser.tab();
    await reopened.session.read();
    expect(await reopened.reports.ask()).toEqual({ kind: "DROP" });

    expect(await reopened.settleOwedRefusal(OWNER_USER_ID)).toBe(true);

    expect(
      browser.connector.documents.get("settings/default")?.["metadata"],
    ).toMatchObject({ [REPORTING_CHOICE_KEY]: false });
    expect(reopened.record.isRefusalOwed(OWNER_USER_ID)).toBe(false);
    await browser.clock.advance(CHOICE_FRESH_FOR_MS + 1);
    expect(await reopened.reports.ask()).toEqual({ kind: "DROP" });
  });

  it("goes on owing a no the connector still does not store, and stores nothing where none is owed", async () => {
    const browser = new Browser();
    browser.store(true);
    const tab = browser.tab();
    await tab.session.read();
    expect(await tab.settleOwedRefusal(OWNER_USER_ID)).toBe(false);
    expect(browser.count(PUT)).toBe(0);

    tab.record.refuse(OWNER_USER_ID);
    await browser.clock.advance(2 * CHOICE_FRESH_FOR_MS);
    browser.connector.answerNext(PUT, 502, { detail: "Bad gateway" });

    expect(await tab.settleOwedRefusal(OWNER_USER_ID)).toBe(false);
    expect(tab.record.isRefusalOwed(OWNER_USER_ID)).toBe(true);
    expect(await tab.reports.ask()).toEqual({ kind: "DROP" });
  });

  it("refuses to read or change the answer of an account the browser is not signed in to", async () => {
    const browser = new Browser();
    const tab = browser.tab();
    await tab.session.read();
    const sentBefore = browser.connector.lines().length;

    expect(await tab.choice.read("another-user")).toMatchObject({ ok: false });
    expect(await tab.choice.write("another-user", false)).toMatchObject({
      ok: false,
    });

    expect(browser.connector.lines()).toHaveLength(sentBefore);
    expect(tab.record.isRefused("another-user")).toBe(false);
  });

  it("tells a tab what another tab learned of the answer", async () => {
    const browser = new Browser();
    const first = browser.tab();
    const second = browser.tab();
    await first.session.read();
    await second.session.read();
    const heard: [string, boolean | null][] = [];
    second.choice.onLearnedElsewhere((accountId, answer) =>
      heard.push([accountId, answer]),
    );

    await first.choice.write(OWNER_USER_ID, true);

    expect(heard[heard.length - 1]).toEqual([OWNER_USER_ID, true]);
  });
});
