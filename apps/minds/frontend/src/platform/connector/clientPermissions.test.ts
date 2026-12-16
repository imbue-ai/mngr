// What an account decided each workspace's pages may use of the user's
// computer, as documents at the connector: a decision read as the account
// stored it, a write built on the document as stored and built again when it
// moved, and a record a newer client wrote left alone.

import { afterEach, describe, expect, it, vi } from "vitest";
import { forwardedResponse } from "../../testing";
import type { Fetcher } from "../result";
import { createConnectorClientPermissions } from "./clientPermissions";
import {
  FakeClientPermissionsConnector,
  decisionsWrite,
} from "./clientPermissions.testing";

const OWNED = "agent-" + "a".repeat(32);
const SHARED = "agent-" + "b".repeat(32);
const LIST = "GET /sync/documents/client_permissions";

afterEach(() => {
  vi.restoreAllMocks();
});

function setUp() {
  const connector = new FakeClientPermissionsConnector();
  const permissions = createConnectorClientPermissions(connector.fetcher);
  return { connector, permissions };
}

describe("an account's client-permission decisions", () => {
  it("are read per workspace, with none held for a workspace the account never answered for", async () => {
    const { connector, permissions } = setUp();
    connector.store(OWNED, {
      settings_format: 1,
      client_permissions: { microphone: "granted" },
    });
    connector.store(SHARED, {
      settings_format: 1,
      client_permissions: { microphone: "denied" },
    });

    expect(permissions.isRead()).toBe(false);
    expect(await permissions.read()).toBeNull();

    expect(permissions.isRead()).toBe(true);
    expect(permissions.held(OWNED)).toEqual({ microphone: "granted" });
    expect(permissions.held(SHARED)).toEqual({ microphone: "denied" });
    expect(permissions.held("agent-" + "c".repeat(32))).toEqual({});
  });

  it("drop a decision this build cannot read, and a removed workspace's record", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const { connector, permissions } = setUp();
    connector.store(OWNED, {
      settings_format: 1,
      client_permissions: { microphone: "maybe", camera: "granted" },
    });
    connector.store(
      SHARED,
      { settings_format: 1, client_permissions: { microphone: "granted" } },
      { state: "deleted" },
    );

    await permissions.read();

    expect(permissions.held(OWNED)).toEqual({ camera: "granted" });
    expect(permissions.held(SHARED)).toEqual({});
  });

  it("read again only once the last read is older than asked", async () => {
    const { connector, permissions } = setUp();

    await permissions.read();
    await permissions.read(60_000);
    await permissions.read();

    expect(connector.lines()).toEqual([LIST, LIST]);
  });

  it("ask a connector that failed no sooner again than one that answered, answering its failure meanwhile", async () => {
    const connector = new FakeClientPermissionsConnector();
    let nowMs = 1_000_000;
    let isFailing = true;
    let sentCount = 0;
    const fetcher: Fetcher = (path, init) => {
      sentCount += 1;
      return isFailing
        ? Promise.resolve(forwardedResponse({ detail: "unavailable" }, 503))
        : connector.fetcher(path, init);
    };
    const permissions = createConnectorClientPermissions(fetcher, () => nowMs);

    expect((await permissions.read(5_000))?.status).toBe(503);
    nowMs += 1_000;
    expect((await permissions.read(5_000))?.status).toBe(503);
    expect(sentCount).toBe(1);
    expect(permissions.isRead()).toBe(false);

    nowMs += 5_000;
    isFailing = false;
    expect(await permissions.read(5_000)).toBeNull();
    expect(sentCount).toBe(2);
    expect(permissions.isRead()).toBe(true);
  });

  it("store a decision in a record of the workspace's own", async () => {
    const { connector, permissions } = setUp();

    const written = await permissions.write(OWNED, "microphone", "granted");

    expect(written).toMatchObject({ ok: true, body: { isWritten: true } });
    expect(connector.documents.get(OWNED)).toMatchObject({
      kind: "client_permissions",
      doc_id: OWNED,
      state: "active",
      revision: 1,
      metadata: {
        settings_format: 1,
        client_permissions: { microphone: "granted" },
      },
    });
    expect(permissions.held(OWNED)).toEqual({ microphone: "granted" });
    expect(connector.lines()).toEqual([LIST, decisionsWrite(OWNED)]);
  });

  it("keep what another client stored beside the decision a write changes", async () => {
    const { connector, permissions } = setUp();
    connector.store(OWNED, {
      settings_format: 1,
      client_permissions: { camera: "denied", microphone: "ask" },
      note: "kept",
    });

    await permissions.write(OWNED, "microphone", "granted");

    expect(connector.documents.get(OWNED)?.metadata).toEqual({
      settings_format: 1,
      client_permissions: { camera: "denied", microphone: "granted" },
      note: "kept",
    });
  });

  it("remove a workspace's record once a write clears its last decision", async () => {
    const { connector, permissions } = setUp();
    connector.store(OWNED, {
      settings_format: 1,
      client_permissions: { microphone: "denied" },
    });

    const cleared = await permissions.write(OWNED, "microphone", null);

    expect(cleared).toMatchObject({ ok: true, body: { isWritten: true } });
    expect(connector.documents.get(OWNED)?.state).toBe("deleted");
    expect(permissions.held(OWNED)).toEqual({});
    expect(await permissions.write(SHARED, "microphone", null)).toMatchObject({
      ok: true,
      body: { isWritten: false },
    });
  });

  it("build a write again on the document another client stored meanwhile", async () => {
    const { connector, permissions } = setUp();
    await permissions.read();
    connector.store(OWNED, {
      settings_format: 1,
      client_permissions: { camera: "granted" },
    });

    const written = await permissions.write(OWNED, "microphone", "denied");

    expect(written).toMatchObject({ ok: true, body: { isWritten: true } });
    expect(connector.documents.get(OWNED)).toMatchObject({
      revision: 2,
      metadata: {
        client_permissions: { camera: "granted", microphone: "denied" },
      },
    });
  });

  it("never write over a record a newer client wrote", async () => {
    const { connector, permissions } = setUp();
    connector.store(OWNED, {
      settings_format: 2,
      client_permissions: { microphone: "granted" },
    });

    const written = await permissions.write(OWNED, "microphone", "denied");

    expect(written).toMatchObject({ ok: false, status: 409 });
    expect(connector.documents.get(OWNED)?.revision).toBe(1);
    expect(permissions.held(OWNED)).toEqual({ microphone: "granted" });
  });
});
