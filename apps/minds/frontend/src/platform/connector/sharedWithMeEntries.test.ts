// What an account keeps about its shares, as documents at the connector: an
// entry read as every client writes it, a write built on the document as
// stored and built again when it moved, and a pasted link held to the form
// and the id the desktop gave it.

import { afterEach, describe, expect, it, vi } from "vitest";
import { forwardedResponse } from "../../testing";
import {
  createSharedWithMeEntries,
  entryOfMetadata,
  manualLinkId,
  normalizeManualLink,
} from "./sharedWithMeEntries";
import { FakeSharingConnector } from "./sharedWithMe.testing";
import type { SharedWithMeEntry } from "./sharedWithMeEntries";

const LINK = "https://shell-1.k3j9.a1b2.us1.example.com/";
const START_MS = Date.parse("2026-11-04T12:00:00Z");
const LIST = "GET /sync/documents/shared_with_me";

const VERDICT: SharedWithMeEntry = {
  kind: "listed",
  link: LINK,
  last_verdict: "refused",
  last_verdict_at: "2026-11-04T12:00:00.000Z",
  label: "",
};

const PASTED: SharedWithMeEntry = {
  kind: "manual",
  link: LINK,
  last_verdict: null,
  last_verdict_at: null,
  label: "Notes",
};

afterEach(() => {
  vi.restoreAllMocks();
});

describe("an entry's metadata", () => {
  it("is read as the page and as a desktop wrote it", () => {
    expect(entryOfMetadata({ ...VERDICT })).toEqual(VERDICT);
    expect(
      entryOfMetadata({
        ...VERDICT,
        last_verdict_at: "2026-11-04T12:00:00.123456+00:00",
      }),
    ).toEqual({
      ...VERDICT,
      last_verdict_at: "2026-11-04T12:00:00.123456+00:00",
    });
  });

  it("reads what it lacks as a listed share's entry with no verdict", () => {
    const bare: SharedWithMeEntry = {
      kind: "listed",
      link: "",
      last_verdict: null,
      last_verdict_at: null,
      label: "",
    };

    expect(entryOfMetadata({})).toEqual(bare);
    expect(entryOfMetadata(null)).toEqual(bare);
    expect(
      entryOfMetadata({ kind: "manual", link: LINK, last_verdict: "" }),
    ).toEqual({ ...bare, kind: "manual", link: LINK });
  });

  it("is no entry when a value is one this build cannot read", () => {
    for (const metadata of [
      { ...VERDICT, last_verdict: "delighted" },
      { ...VERDICT, kind: "borrowed" },
      { ...VERDICT, kind: null },
      { ...VERDICT, link: 7 },
      { ...VERDICT, last_verdict_at: "yesterday" },
    ])
      expect(entryOfMetadata(metadata), JSON.stringify(metadata)).toBeNull();
  });
});

describe("the entries an account keeps at the connector", () => {
  it("holds nothing before the connector was read, and says so", () => {
    const entries = createSharedWithMeEntries(
      new FakeSharingConnector().fetcher,
    );

    expect(entries.isRead()).toBe(false);
    expect(entries.held()).toEqual({});
  });

  it("reads every entry that stands, and skips the removed and the unreadable", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const store = new FakeSharingConnector();
    store.store("agent-1", VERDICT);
    store.store("agent-2", { ...VERDICT, last_verdict: "delighted" });
    store.store("agent-3", PASTED, { state: "deleted" });
    store.store("pasted", PASTED, { document_format: 2 });
    const entries = createSharedWithMeEntries(store.fetcher);

    expect(await entries.read()).toBeNull();

    expect(entries.isRead()).toBe(true);
    expect(entries.held()).toEqual({ "agent-1": VERDICT, pasted: PASTED });
    expect(warn).toHaveBeenCalledTimes(1);
  });

  it("reads again only once what it holds is as old as the caller allows", async () => {
    let nowMs = START_MS;
    const store = new FakeSharingConnector();
    const entries = createSharedWithMeEntries(store.fetcher, () => nowMs);

    await entries.read(60_000);
    nowMs += 59_999;
    await entries.read(60_000);
    expect(store.documentLines()).toEqual([LIST]);

    nowMs += 1;
    await entries.read(60_000);
    await entries.read();
    expect(store.documentLines()).toEqual([LIST, LIST, LIST]);
  });

  it("keeps what it holds when the connector cannot be read", async () => {
    const store = new FakeSharingConnector();
    store.store("agent-1", VERDICT);
    const entries = createSharedWithMeEntries(store.fetcher);
    await entries.read();

    store.intercept = () => forwardedResponse({ detail: "down" }, 503);
    expect(await entries.read()).toMatchObject({ ok: false, status: 503 });
    store.intercept = () => forwardedResponse({ documents: "none" });
    expect(await entries.read()).toMatchObject({ ok: false, status: 502 });

    expect(entries.held()).toEqual({ "agent-1": VERDICT });
  });

  it("writes a first entry as a new document, in the names the desktop reads", async () => {
    const store = new FakeSharingConnector();
    const entries = createSharedWithMeEntries(store.fetcher, () => START_MS);

    const written = await entries.write("agent-1", (stored) => {
      expect(stored).toBeNull();
      return { put: VERDICT };
    });

    expect(written).toEqual({
      ok: true,
      status: 200,
      body: { isWritten: true },
    });
    expect(store.documentLines()).toEqual([
      LIST,
      "PUT /sync/documents/shared_with_me/agent-1",
    ]);
    expect(store.documentsSent[1].body).toEqual({
      kind: "shared_with_me",
      doc_id: "agent-1",
      document_format: 1,
      revision: 1,
      state: "active",
      metadata: VERDICT,
      created_at: "2026-11-04T12:00:00.000Z",
      updated_at: "2026-11-04T12:00:00.000Z",
    });
    expect(entries.held()).toEqual({ "agent-1": VERDICT });
  });

  it("writes nothing for a change that leaves the entry, or removes one that is not there", async () => {
    const store = new FakeSharingConnector();
    store.store("gone", PASTED, { state: "deleted" });
    const entries = createSharedWithMeEntries(store.fetcher);

    for (const key of ["agent-1", "gone"])
      for (const change of ["LEAVE", "REMOVE"] as const)
        expect(await entries.write(key, () => change)).toEqual({
          ok: true,
          status: 200,
          body: { isWritten: false },
        });
    expect(store.documentLines()).toEqual([LIST]);
  });

  it("removes an entry by marking its document deleted, and writes a new one over it later", async () => {
    const store = new FakeSharingConnector();
    const entries = createSharedWithMeEntries(store.fetcher);
    await entries.write("pasted", () => ({ put: PASTED }));

    await entries.write("pasted", () => "REMOVE");

    expect(store.documents.get("pasted")).toMatchObject({
      state: "deleted",
      revision: 2,
      metadata: PASTED,
    });
    expect(entries.held()).toEqual({});

    await entries.write("pasted", (stored) => {
      expect(stored).toBeNull();
      return { put: { ...PASTED, label: "Again" } };
    });

    expect(store.documents.get("pasted")).toMatchObject({
      state: "active",
      revision: 3,
      metadata: { ...PASTED, label: "Again" },
    });
  });

  it("builds a refused write again on the document the connector answered", async () => {
    const store = new FakeSharingConnector();
    store.store("agent-1", { ...VERDICT, last_verdict: "offline" });
    const entries = createSharedWithMeEntries(store.fetcher);
    await entries.read();
    // Another window recorded a verdict after this one read.
    store.store("agent-1", { ...VERDICT, last_verdict: "admitted" });
    const seen: (string | null)[] = [];

    const written = await entries.write("agent-1", (stored) => {
      seen.push(stored?.last_verdict ?? null);
      return { put: { ...VERDICT, label: `after ${stored?.last_verdict}` } };
    });

    expect(written.ok).toBe(true);
    expect(seen).toEqual(["offline", "admitted"]);
    expect(store.documents.get("agent-1")).toMatchObject({
      revision: 3,
      metadata: { label: "after admitted" },
    });
  });

  it("writes a first document when the one it held is gone from the connector", async () => {
    const store = new FakeSharingConnector();
    store.store("pasted", PASTED);
    const entries = createSharedWithMeEntries(store.fetcher);
    await entries.read();
    // The connector's retention purged the document another window removed.
    store.documents.delete("pasted");

    const written = await entries.write("pasted", () => ({ put: PASTED }));

    expect(written.ok).toBe(true);
    expect(store.documents.get("pasted")).toMatchObject({ revision: 1 });
  });

  it("gives up on a document that keeps moving, and says so", async () => {
    const store = new FakeSharingConnector();
    const entries = createSharedWithMeEntries(store.fetcher);
    await entries.read();
    store.intercept = (line) => {
      if (line === LIST) return null;
      store.store("agent-1", VERDICT);
      return forwardedResponse(
        {
          detail: {
            code: "revision_conflict",
            message: "revision conflict",
            stored: store.documents.get("agent-1"),
          },
        },
        409,
      );
    };

    const written = await entries.write("agent-1", () => ({ put: VERDICT }));

    expect(written).toMatchObject({
      ok: false,
      status: 409,
      body: { code: "conflict" },
    });
    expect(store.documentLines().filter((line) => line !== LIST)).toHaveLength(
      4,
    );
  });

  it("never writes a document a newer client wrote, held or met on the way", async () => {
    const tooNew = {
      ok: false,
      status: 409,
      body: {
        error:
          "This shared-workspace entry was written by a newer version of Imbue Studio and can only be changed there.",
        code: "too_new",
      },
    };
    const held = new FakeSharingConnector();
    held.store("agent-1", VERDICT, { document_format: 2 });
    const knowing = createSharedWithMeEntries(held.fetcher);

    expect(await knowing.write("agent-1", () => "REMOVE")).toEqual(tooNew);
    expect(held.documentLines()).toEqual([LIST]);

    const moved = new FakeSharingConnector();
    const unknowing = createSharedWithMeEntries(moved.fetcher);
    await unknowing.read();
    moved.store("agent-1", VERDICT, { document_format: 2 });

    expect(await unknowing.write("agent-1", () => ({ put: VERDICT }))).toEqual(
      tooNew,
    );
    expect(moved.documents.get("agent-1")?.revision).toBe(1);
  });

  it("says a write was not saved in the connector's words, and leaves a silent connector as nobody's answer", async () => {
    const store = new FakeSharingConnector();
    const entries = createSharedWithMeEntries(store.fetcher);
    await entries.read();
    store.intercept = () =>
      forwardedResponse(
        {
          detail: {
            code: "document_limit_exceeded",
            message:
              "the account already holds 500 documents of kind 'shared_with_me'",
            limit: 500,
          },
        },
        409,
      );

    expect(await entries.write("agent-1", () => ({ put: VERDICT }))).toEqual({
      ok: false,
      status: 409,
      body: {
        error:
          "Could not save the change to what is shared with you: the account already holds 500 documents of kind 'shared_with_me'",
        code: "document_limit_exceeded",
      },
      answeredBy: "upstream",
    });

    store.intercept = () => {
      throw new TypeError("Failed to fetch");
    };

    expect(await entries.write("agent-1", () => ({ put: VERDICT }))).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
  });

  it("does not let a read that was out while a write landed undo the write", async () => {
    const store = new FakeSharingConnector();
    const entries = createSharedWithMeEntries(store.fetcher);
    await entries.read();
    // The next read is answered what the connector held before the write,
    // and only once the write has landed.
    let answerRead: () => void = () => undefined;
    const written = new Promise<void>((resolve) => {
      answerRead = resolve;
    });
    store.intercept = (line) =>
      line === LIST
        ? written.then(() => forwardedResponse({ documents: [] }))
        : null;

    const reading = entries.read();
    await entries.write("agent-1", () => ({ put: VERDICT }));
    answerRead();
    await reading;

    expect(entries.held()).toEqual({ "agent-1": VERDICT });
  });

  it("does not let a read that was out while a write was refused put back what the refusal replaced", async () => {
    const store = new FakeSharingConnector();
    store.store("agent-1", VERDICT);
    const entries = createSharedWithMeEntries(store.fetcher);
    await entries.read();
    // The next read is answered what the connector held before another
    // window's write, and only once this window's write has been refused.
    const storedBefore = store.documents.get("agent-1");
    let answerRead: () => void = () => undefined;
    const refused = new Promise<void>((resolve) => {
      answerRead = resolve;
    });
    store.intercept = (line) =>
      line === LIST
        ? refused.then(() => forwardedResponse({ documents: [storedBefore] }))
        : null;
    const admitted: SharedWithMeEntry = {
      ...VERDICT,
      last_verdict: "admitted",
    };

    const reading = entries.read();
    store.store("agent-1", admitted);
    const written = await entries.write("agent-1", (stored) =>
      stored?.last_verdict === "admitted" ? "LEAVE" : { put: admitted },
    );
    answerRead();
    await reading;

    expect(written).toMatchObject({ ok: true, body: { isWritten: false } });
    expect(entries.held()).toEqual({ "agent-1": admitted });
  });

  it("does not let the answer of an earlier read replace a later read's", async () => {
    const store = new FakeSharingConnector();
    const entries = createSharedWithMeEntries(store.fetcher);
    // The first read is answered what the connector held when it was sent,
    // and only once the second has been answered.
    let answerFirst: () => void = () => undefined;
    const secondAnswered = new Promise<void>((resolve) => {
      answerFirst = resolve;
    });
    let readCount = 0;
    store.intercept = (line) => {
      if (line !== LIST) return null;
      readCount += 1;
      return readCount === 1
        ? secondAnswered.then(() => forwardedResponse({ documents: [] }))
        : null;
    };

    const first = entries.read();
    store.store("agent-1", VERDICT);
    await entries.read();
    answerFirst();

    expect(await first).toBeNull();
    expect(readCount).toBe(2);
    expect(entries.held()).toEqual({ "agent-1": VERDICT });
  });
});

describe("normalizeManualLink", () => {
  it("keeps the https origin alone, with a trailing slash", () => {
    expect(
      normalizeManualLink("  https://Shell-1.K3J9.example.com/chat?x=1#top "),
    ).toBe("https://shell-1.k3j9.example.com/");
    expect(normalizeManualLink("HTTPS://shell-1.example.com")).toBe(
      "https://shell-1.example.com/",
    );
  });

  it("keeps a port that is not the default one", () => {
    expect(normalizeManualLink("https://shell-1.example.com:8443/x")).toBe(
      "https://shell-1.example.com:8443/",
    );
    expect(normalizeManualLink("https://shell-1.example.com:443/")).toBe(
      "https://shell-1.example.com/",
    );
  });

  it("refuses what is not the https address of a host", () => {
    for (const raw of [
      "",
      "   ",
      "shell-1.example.com",
      "http://shell-1.example.com/",
      "https:shell-1.example.com",
      "https://",
      "https://user@shell-1.example.com/",
      "https://user:secret@shell-1.example.com/",
      "https://@shell-1.example.com/",
      "https://[::1]/",
      "https://shell-1.example.com:99999/",
      "javascript:alert(1)",
    ])
      expect(normalizeManualLink(raw), raw).toBeNull();
  });
});

describe("manualLinkId", () => {
  it("is the id the desktop gives the same link", async () => {
    // hashlib.sha256(link.encode()).hexdigest()[:40], which is how the
    // desktop's backend named the documents of the links it stored.
    expect(await manualLinkId(LINK)).toBe(
      "44dfc29c9c53c31b69997338ff6d4e3e934a27ad",
    );
    expect(
      await manualLinkId("https://notes-7f3a9c1e.zz9.b2.us1.example.com/"),
    ).toBe("03e3352f9c4b63b64df244b22bd3d075327e4d92");
  });
});
