// The web's machine client and its sender against a stand-in machine origin.

import { describe, expect, it, vi } from "vitest";
import {
  isChangeUnconfirmedCode,
  machineFailure,
  SAVE_CHANGE,
} from "../../../machine/wording";
import { createConnectorApi } from "../../connector/api";
import { createAuthSandboxes } from "../../connector/authSandboxes";
import type { MachineClient } from "../../machine/client";
import {
  machineRequest,
  machineSnapshot,
  machineUpdate,
} from "../../machine/fixtures.testing";
import { refusalCodeOf } from "../../machine/sender";
import type { Fetcher, RequestResult } from "../../result";
import type { RecordSecrets } from "../account/recordSecrets";
import type {
  RecordResult,
  WorkspaceRecord,
} from "../account/workspaceRecords";
import { bytesToBase64 } from "../account/secretbox";
import { FakeClock, FakeConnector } from "../fakeConnector.testing";
import { SIGNED_KEY_PATH, SIGNED_REFUSAL_CODES } from "../signing/contract";
import type { InnerAnswer, SignedKeyAnswer } from "../signing/contract";
import { MACHINE_ORIGIN } from "../workspace/fakeGateway.testing";
import { NoMachineOriginError } from "../workspace/reach";
import { createWebMachineClient } from "./client";
import { FakeMachine, testWorkspaceKey } from "./fakeMachine.testing";
import { createWorkspaceKeys, signingKeyPemOf } from "./keys";
import { createPendingRequestsBook } from "./requests";
import type { PendingRequestsBook } from "./requests";
import { createWebMachineSender, WEB_SENDER_CODES } from "./sender";

const WORKSPACE_ID = "agent-" + "a".repeat(32);
const HOST_ID = "host-0d0e5d8344bc4b019948c3c6266c573e";
const NOW_MS = Date.parse("2026-11-29T12:00:00Z");

const GRANT = {
  scope: "slack-api",
  account: "",
  permissions: ["slack-chat-read"],
};

/** A workspace's record as a test holds it: the contents of its encrypted
 * part, which the record names by a text that changes with them. */
interface World {
  machine: FakeMachine;
  client: MachineClient;
  book: PendingRequestsBook;
  /** The contents of the record's encrypted part; null for a record with none. */
  secrets: RecordSecrets | null;
  /** Why the encrypted part cannot be opened, when it cannot. */
  secretsFailure: RecordResult<never> | null;
  /** Why the machine origin is not found, when it is not. */
  originError: Error | null;
  /** How the fetcher fails before it sends anything, when it does. */
  fetchError: Error | null;
  /** The query whoever carries a request sends it on under; "" for none. */
  carriersQuery: string;
  /** How many times the record was read from the connector again. */
  freshReadCount: number;
  /** The tab's clock, in milliseconds. */
  nowMs: number;
  /** Put the record's contents in place of the ones the connector stores,
   * as another client does. The tab goes on holding the record it last
   * listed until it reads the connector again. */
  writeSecrets(secrets: RecordSecrets | null): void;
  /** Write the record and have the tab list it, as a tab opened afterwards. */
  writeSecretsAndList(secrets: RecordSecrets | null): void;
}

async function world(): Promise<World> {
  const key = await testWorkspaceKey();
  const machine = await FakeMachine.create(HOST_ID, () => NOW_MS);
  machine.authorize(key.publicKeyLine);
  let revision = 1;
  // The encrypted part of each revision, and the revision the tab last listed.
  const secretsByRevision = new Map<number, RecordSecrets | null>();
  let listedRevision = 1;
  const state: World = {
    machine,
    client: null as unknown as MachineClient,
    book: createPendingRequestsBook(),
    secrets: {
      ssh_private_key: key.privateKeyPem,
      doorway_answer_key: machine.answerKeyLine,
    },
    secretsFailure: null,
    originError: null,
    fetchError: null,
    carriersQuery: "",
    freshReadCount: 0,
    nowMs: NOW_MS,
    writeSecrets(secrets) {
      state.secrets = secrets;
      revision += 1;
      secretsByRevision.set(revision, secrets);
    },
    writeSecretsAndList(secrets) {
      state.writeSecrets(secrets);
      listedRevision = revision;
    },
  };
  secretsByRevision.set(revision, state.secrets);
  const listedRecord = (): WorkspaceRecord =>
    ({
      agent_id: WORKSPACE_ID,
      host_id: HOST_ID,
      display_name: "Alpha",
      color: "#3c3d06",
      provider_kind: "imbue_cloud_owner",
      state: "active",
      revision: listedRevision,
      encrypted_secrets:
        secretsByRevision.get(listedRevision) === null
          ? null
          : `sealed-${listedRevision}`,
    }) as unknown as WorkspaceRecord;
  const machineFetcher = (): Fetcher => (path, init) => {
    if (state.fetchError !== null) return Promise.reject(state.fetchError);
    return machine.answer({
      method: init?.method ?? "GET",
      url: `${MACHINE_ORIGIN}${path}${state.carriersQuery}`,
      init: init ?? {},
    });
  };
  state.client = createWebMachineClient({
    machineFetcher,
    findMachineOrigin: () =>
      state.originError === null
        ? Promise.resolve(MACHINE_ORIGIN)
        : Promise.reject(state.originError),
    keys: createWorkspaceKeys({
      recordOf: (_workspaceId, { isFresh }) => {
        if (isFresh) {
          state.freshReadCount += 1;
          listedRevision = revision;
        }
        return Promise.resolve(listedRecord());
      },
      secretsOf: (record) =>
        Promise.resolve(
          state.secretsFailure ?? {
            ok: true,
            value: secretsByRevision.get(record.revision) ?? null,
          },
        ),
    }),
    book: state.book,
    workspaceOf: () => ({ name: "Alpha", accent: "#3c3d06" }),
    now: () => state.nowMs,
    // No test here signs in: the sign-in's own suite does (`../signin/flow.test.ts`).
    sandboxes: createAuthSandboxes(
      createConnectorApi(new FakeConnector(new FakeClock()).fetcher),
    ),
    signIn: { hostIdOf: () => Promise.resolve(HOST_ID) },
  });
  return state;
}

function codeOf(result: RequestResult): string | null {
  return refusalCodeOf(result);
}

describe("a read through the signed path", () => {
  it("reads the machine's key, then carries the operation in an envelope and answers what the machine answered", async () => {
    const { machine, client } = await world();
    machine.snapshot = machineSnapshot({ catalog_version: "catalog-7" });

    const snapshot = await client.state.snapshot(WORKSPACE_ID);

    expect(snapshot).toEqual({ ok: true, status: 200, body: machine.snapshot });
    // The status the operation is chosen by is carried the same way.
    expect(machine.received).toEqual([
      "GET /doorway/v1/signed/key",
      "POST /doorway/v1/signed",
      "POST /doorway/v1/signed",
    ]);
    expect(machine.lines()).toEqual([
      "GET /doorway/v1/status",
      "GET /doorway/v1/snapshot",
    ]);
    expect(machine.carried[1].body).toBeNull();
  });

  it("reads the machine's key and its status once for the life of the tab", async () => {
    const { machine, client } = await world();

    await client.state.snapshot(WORKSPACE_ID);
    await client.state.catalog(WORKSPACE_ID);
    await client.doorway.keptStatus(WORKSPACE_ID);

    expect(
      machine.received.filter((line) => line.endsWith("/signed/key")),
    ).toHaveLength(1);
    expect(machine.lines()).toEqual([
      "GET /doorway/v1/status",
      "GET /doorway/v1/snapshot",
      "GET /doorway/v1/catalog",
    ]);
  });

  it("answers the doorway's status, with the listener the request came through", async () => {
    const { machine, client } = await world();

    const status = await client.doorway.status(WORKSPACE_ID);

    expect(status).toMatchObject({
      ok: true,
      body: {
        role: "machine",
        signed_listener: {
          state: "OPEN",
          host_id: HOST_ID,
          answer_key: machine.answerKeyLine,
        },
      },
    });
  });
});

describe("a write through the signed path", () => {
  it("carries the operation's body, and answers the snapshot the machine left", async () => {
    const { machine, client } = await world();

    const granted = await client.policy.grant(WORKSPACE_ID, GRANT);

    expect(granted).toEqual({
      ok: true,
      status: 200,
      body: { snapshot: machine.snapshot },
    });
    expect(machine.carried[1]).toMatchObject({
      method: "POST",
      path: "/doorway/v1/policy/grant",
      body: GRANT,
    });
  });

  it("answers an operation's own refusal as the machine's, with its code", async () => {
    const { machine, client } = await world();
    machine.onOperation = (inner) =>
      inner.path.endsWith("/policy/revoke")
        ? {
            status: 409,
            body: {
              code: "ACCOUNT_NOT_STORED",
              error: "No such account.",
              detail: null,
            },
          }
        : null;

    const revoked = await client.policy.revoke(WORKSPACE_ID, {
      service: "slack",
      account: "",
    });

    expect(revoked).toEqual({
      ok: false,
      status: 409,
      body: {
        code: "ACCOUNT_NOT_STORED",
        error: "No such account.",
        detail: null,
      },
      answeredBy: "upstream",
    });
  });

  it("refuses an answer of a shape it cannot read, as every platform does", async () => {
    const { machine, client } = await world();
    machine.onOperation = (inner) =>
      inner.path.endsWith("/snapshot")
        ? { status: 200, body: { nothing: 1 } }
        : null;

    const snapshot = await client.state.snapshot(WORKSPACE_ID);

    expect(snapshot).toMatchObject({
      ok: false,
      status: 502,
      answeredBy: "upstream",
    });
  });
});

describe("an operation the doorway's status does not name", () => {
  it("is refused as not served, and nothing is sent for it", async () => {
    const { machine, client } = await world();
    machine.operations = ["snapshot", "catalog"];

    const granted = await client.policy.grant(WORKSPACE_ID, GRANT);
    const again = await client.policy.grant(WORKSPACE_ID, GRANT);

    expect(codeOf(granted)).toBe("OPERATION_NOT_SERVED");
    expect(codeOf(again)).toBe("OPERATION_NOT_SERVED");
    expect(machine.lines()).toEqual(["GET /doorway/v1/status"]);
  });

  it("is sent once more by a status read again, when the machine stops serving one its status named", async () => {
    const { machine, client } = await world();
    await client.state.snapshot(WORKSPACE_ID);
    machine.operations = ["snapshot"];

    const granted = await client.policy.grant(WORKSPACE_ID, GRANT);

    expect(codeOf(granted)).toBe("OPERATION_NOT_SERVED");
    expect(machine.lines()).toEqual([
      "GET /doorway/v1/status",
      "GET /doorway/v1/snapshot",
      "POST /doorway/v1/policy/grant",
      "GET /doorway/v1/status",
    ]);
  });
});

describe("the read of the update of a machine's own software, through the signed path", () => {
  it("answers what the machine holds", async () => {
    const { machine, client } = await world();

    const read = await client.update.read(WORKSPACE_ID);

    expect(read).toEqual({ ok: true, status: 200, body: machine.update });
    expect(machine.lines()).toEqual([
      "GET /doorway/v1/status",
      "GET /doorway/v1/update",
    ]);
  });

  it("is refused, and not sent, for a machine whose doorway does not name it", async () => {
    const { machine, client } = await world();
    machine.operations = ["snapshot"];

    const read = await client.update.read(WORKSPACE_ID);

    expect(codeOf(read)).toBe("OPERATION_NOT_SERVED");
    expect(machine.lines()).toEqual(["GET /doorway/v1/status"]);
  });

  it("drops a kept status that names another version, so an operation the machine came to serve is sent", async () => {
    const { machine, client } = await world();
    machine.operations = ["snapshot", "update"];
    const before = await client.policy.grant(WORKSPACE_ID, GRANT);
    // The workspace's update replaced the machine's software.
    machine.update = machineUpdate({ installed_version: "0.3.0" });
    machine.operations = ["snapshot", "update", "policy.grant"];

    await client.update.read(WORKSPACE_ID);
    const after = await client.policy.grant(WORKSPACE_ID, GRANT);

    expect(codeOf(before)).toBe("OPERATION_NOT_SERVED");
    expect(after.ok).toBe(true);
    expect(machine.lines()).toEqual([
      "GET /doorway/v1/status",
      "GET /doorway/v1/update",
      "GET /doorway/v1/status",
      "POST /doorway/v1/policy/grant",
    ]);
  });
});

describe("a refusal outside the envelope", () => {
  it.each([
    { code: "SIGNATURE_REFUSED" as const, detail: "BAD_DIGEST", status: 401 },
    { code: "WEB_ACCESS_CLOSED" as const, detail: null, status: 403 },
    { code: "BAD_ENVELOPE" as const, detail: null, status: 400 },
    { code: "BODY_TOO_LARGE" as const, detail: null, status: 413 },
  ])(
    "fails the call with $code, as the machine signed it, and sends nothing more",
    async ({ code, detail, status }) => {
      const { machine, client } = await world();
      machine.refusing = { code, detail };

      const snapshot = await client.state.snapshot(WORKSPACE_ID);

      expect(snapshot).toMatchObject({
        ok: false,
        status,
        body: { code, detail },
        answeredBy: "upstream",
      });
      expect(machine.received).toEqual([
        "GET /doorway/v1/signed/key",
        "POST /doorway/v1/signed",
      ]);
    },
  );

  it("is refused by the machine for a key that may not sign, which fails the call", async () => {
    const { machine, client, writeSecretsAndList } = await world();
    const stranger = await testWorkspaceKey(9);
    writeSecretsAndList({
      ssh_private_key: stranger.privateKeyPem,
      doorway_answer_key: machine.answerKeyLine,
    });

    const snapshot = await client.state.snapshot(WORKSPACE_ID);

    expect(snapshot).toMatchObject({
      ok: false,
      status: 401,
      body: { code: "SIGNATURE_REFUSED", detail: "UNKNOWN_KEY" },
    });
    expect(machine.received).toEqual(["GET /doorway/v1/signed/key"]);
  });

  it("is not acted on when it is not signed: the machine was not reached", async () => {
    const { machine, client } = await world();
    await client.state.snapshot(WORKSPACE_ID);
    await machine.restart();
    machine.isRefusalUnsigned = true;

    const snapshot = await client.state.snapshot(WORKSPACE_ID);

    // An unsigned `KEY_UNKNOWN` names a key anyone could have put there.
    expect(codeOf(snapshot)).toBe("MACHINE_NOT_REACHED");
    expect(machine.lines()).toEqual([
      "GET /doorway/v1/status",
      "GET /doorway/v1/snapshot",
    ]);
  });

  it("is the machine not reached when it is for a path the listener does not serve, and is not sent again as an operation the doorway stopped serving", async () => {
    const state = await world();
    const { machine, client } = state;
    await client.state.snapshot(WORKSPACE_ID);
    const receivedBefore = machine.received.length;
    // A request sent on under a query is refused by the listener, signed for
    // the path the tab signed, under the code an operation that is not served
    // answers inside the envelope.
    state.carriersQuery = "?sent-on=1";

    const revoked = await client.policy.revoke(WORKSPACE_ID, {
      service: "slack",
      account: "",
    });

    expect(codeOf(revoked)).toBe("MACHINE_NOT_REACHED");
    expect(machine.received.slice(receivedBefore)).toEqual([
      "POST /doorway/v1/signed",
    ]);
  });
});

describe("a clock that is wrong", () => {
  it("is learned from the machine's refusal, and the request is sent once more with the machine's time", async () => {
    const state = await world();
    const { machine, client } = state;
    // The tab's clock is ten minutes behind the machine's.
    machine.clockOffsetSeconds = 600;

    const snapshot = await client.state.snapshot(WORKSPACE_ID);

    expect(snapshot.ok).toBe(true);
    expect(machine.received.slice(0, 2)).toEqual([
      "GET /doorway/v1/signed/key",
      "GET /doorway/v1/signed/key",
    ]);
    expect(machine.carried.map((each) => each.signedAt)).toEqual([
      machine.now(),
      machine.now(),
    ]);
  });

  it("is learned from the key answer too, when it is within what the machine accepts", async () => {
    const { machine, client } = await world();
    machine.clockOffsetSeconds = 45;

    await client.state.snapshot(WORKSPACE_ID);

    expect(machine.carried[0].signedAt).toBe(machine.now());
  });

  it("is learned again when the tab's clock moves after the key was read", async () => {
    const state = await world();
    const { machine, client } = state;
    await client.state.snapshot(WORKSPACE_ID);
    // The device's clock is set an hour back.
    state.nowMs -= 3_600_000;

    const again = await client.state.catalog(WORKSPACE_ID);

    expect(again.ok).toBe(true);
    expect(machine.lines()).toEqual([
      "GET /doorway/v1/status",
      "GET /doorway/v1/snapshot",
      "GET /doorway/v1/catalog",
    ]);
    expect(machine.carried[2].signedAt).toBe(machine.now());
  });

  it("is learned once for a call: a machine that goes on refusing the clock is sent one more request, and no more", async () => {
    const { machine, client } = await world();
    await client.state.snapshot(WORKSPACE_ID);
    const receivedBefore = machine.received.length;
    machine.refusing = { code: "CLOCK_REFUSED", detail: null, isStated: true };

    const catalog = await client.state.catalog(WORKSPACE_ID);

    expect(codeOf(catalog)).toBe("CLOCK_REFUSED");
    expect(machine.received.slice(receivedBefore)).toEqual([
      "POST /doorway/v1/signed",
      "POST /doorway/v1/signed",
    ]);
  });

  it("fails the call with the machine's refusal when a refusal of the clock names no time", async () => {
    const { machine, client } = await world();
    await client.state.snapshot(WORKSPACE_ID);
    machine.refusing = { code: "CLOCK_REFUSED", detail: null };

    const snapshot = await client.state.snapshot(WORKSPACE_ID);

    expect(codeOf(snapshot)).toBe("CLOCK_REFUSED");
    // The refusal names no time, so there is nothing to learn and no second try.
    expect(
      machine.received.filter((line) => line === "POST /doorway/v1/signed"),
    ).toHaveLength(3);
  });
});

describe("an encryption key that changed", () => {
  it("is taken from the machine's signed refusal, and the request is sent once more", async () => {
    const { machine, client } = await world();
    await client.state.snapshot(WORKSPACE_ID);
    const receivedBefore = machine.received.length;
    await machine.restart();

    const granted = await client.policy.grant(WORKSPACE_ID, GRANT);

    expect(granted.ok).toBe(true);
    // Refused once for the key it no longer holds, and carried the second
    // time. The key is not asked for again.
    expect(machine.received.slice(receivedBefore)).toEqual([
      "POST /doorway/v1/signed",
      "POST /doorway/v1/signed",
    ]);
    expect(machine.lines()).toEqual([
      "GET /doorway/v1/status",
      "GET /doorway/v1/snapshot",
      "POST /doorway/v1/policy/grant",
    ]);
  });
});

describe("a refusal of the encryption key that names no key", () => {
  it("fails the call with the machine's refusal, and nothing is sent again", async () => {
    const { machine, client } = await world();
    await client.state.snapshot(WORKSPACE_ID);
    const sentBefore = machine.received.length;
    machine.refusing = { code: "KEY_UNKNOWN", detail: null };

    const snapshot = await client.state.snapshot(WORKSPACE_ID);

    expect(codeOf(snapshot)).toBe("KEY_UNKNOWN");
    expect(machine.received.slice(sentBefore)).toEqual([
      "POST /doorway/v1/signed",
    ]);
  });
});

describe("an encryption key a machine goes on saying it does not hold", () => {
  it("is taken once for a call: the machine is sent one more request, and no more", async () => {
    const { machine, client } = await world();
    await client.state.snapshot(WORKSPACE_ID);
    const receivedBefore = machine.received.length;
    machine.refusing = { code: "KEY_UNKNOWN", detail: null, isStated: true };

    const granted = await client.policy.grant(WORKSPACE_ID, GRANT);

    expect(codeOf(granted)).toBe("KEY_UNKNOWN");
    expect(machine.received.slice(receivedBefore)).toEqual([
      "POST /doorway/v1/signed",
      "POST /doorway/v1/signed",
    ]);
    expect(
      machine.lines().filter((line) => line.endsWith("/policy/grant")),
    ).toEqual([]);
  });
});

describe("an answer of the machine's own that the tab cannot read", () => {
  const unreadable = (detail: string): RequestResult => ({
    ok: false,
    status: 502,
    body: { error: "The machine's answer could not be read.", detail },
    answeredBy: "upstream",
  });
  const UNUSABLE_KEY =
    "the machine's encryption key is not one this build can seal a request to";
  const envelopesSent = (machine: FakeMachine): number =>
    machine.received.filter((line) => line === "POST /doorway/v1/signed")
      .length;

  it.each<{ name: string; arrange: (machine: FakeMachine) => void }>([
    {
      name: "a key of another suite",
      arrange: (machine) => {
        machine.keyAnswerOverride = {
          suite: "DHKEM-P256" as SignedKeyAnswer["suite"],
        };
      },
    },
    {
      name: "a key of another length",
      arrange: (machine) => {
        machine.keyAnswerOverride = { public_key: "c2hvcnQ=" };
      },
    },
  ])("is $name, to which nothing is sealed", async ({ arrange }) => {
    const { machine, client } = await world();
    arrange(machine);

    const snapshot = await client.state.snapshot(WORKSPACE_ID);

    expect(snapshot).toEqual(unreadable(UNUSABLE_KEY));
    expect(envelopesSent(machine)).toBe(0);
  });

  it.each<{
    name: string;
    arrange: (machine: FakeMachine) => void;
    detail: string;
  }>([
    {
      name: "that does not open for the request",
      arrange: (machine) => {
        machine.changeSealedAnswer = (sealed) => ({
          ...sealed,
          nonce: bytesToBase64(new Uint8Array(32)),
        });
      },
      detail: "the answer does not open with this request's key",
    },
    {
      name: "that is no envelope",
      arrange: (machine) => {
        machine.changeSealedAnswer = () => null;
      },
      detail: "the answer is no envelope",
    },
  ])(
    "is an answer to an envelope $name, and says so",
    async ({ arrange, detail }) => {
      const { machine, client } = await world();
      await client.state.snapshot(WORKSPACE_ID);
      const sentBefore = envelopesSent(machine);
      arrange(machine);

      const snapshot = await client.state.snapshot(WORKSPACE_ID);

      expect(snapshot).toEqual(unreadable(detail));
      expect(envelopesSent(machine)).toBe(sentBefore + 1);
    },
  );
});

describe("a step of the signed path that stops on an error", () => {
  it("is answered as a machine that was not reached and logged, since no method of a client rejects", async () => {
    const logged = vi
      .spyOn(console, "error")
      .mockImplementation(() => undefined);
    const stopped = new Error("this browser signs with no Ed25519 key");
    const sender = createWebMachineSender({
      machineFetcher: () => () => Promise.reject(new Error("never asked")),
      findMachineOrigin: () => Promise.resolve(MACHINE_ORIGIN),
      keys: { load: () => Promise.reject(stopped) },
    });

    const status = await sender.status(WORKSPACE_ID);

    expect(status.ok).toBe(false);
    expect(refusalCodeOf(status)).toBe("MACHINE_NOT_REACHED");
    expect(status).toMatchObject({ body: { detail: stopped.message } });
    expect(logged).toHaveBeenCalledWith(expect.any(String), stopped);
    logged.mockRestore();
  });
});

describe("an answer whose content type was changed on its way", () => {
  it("is read as the machine signed it, since no signature covers the header", async () => {
    const { machine, client } = await world();
    machine.answerContentType = "text/html";

    const snapshot = await client.state.snapshot(WORKSPACE_ID);

    expect(snapshot).toEqual({ ok: true, status: 200, body: machine.snapshot });
    expect(machine.received).toEqual([
      `GET ${SIGNED_KEY_PATH}`,
      "POST /doorway/v1/signed",
      "POST /doorway/v1/signed",
    ]);
  });
});

describe("an answer the record's key did not sign", () => {
  it("has the record read again, and is tried once more with the key the record now names", async () => {
    const state = await world();
    const { machine, client } = state;
    await client.state.snapshot(WORKSPACE_ID);
    // The doorway lost its answer key and made another, and a desktop wrote
    // the new one into the record.
    await machine.remakeAnswerKey();
    state.writeSecrets({
      ...state.secrets,
      doorway_answer_key: machine.answerKeyLine,
    });
    const keyReadCount = (): number =>
      machine.received.filter((line) => line === `GET ${SIGNED_KEY_PATH}`)
        .length;
    const keyReadsBefore = keyReadCount();

    const catalog = await client.state.catalog(WORKSPACE_ID);

    expect(catalog.ok).toBe(true);
    expect(state.freshReadCount).toBe(1);
    // The encryption key the tab held was the machine's on the word of the
    // key the record no longer names, so it is read again under the new one.
    expect(keyReadCount() - keyReadsBefore).toBe(1);
  });

  it("fails the call as unverified when the record still names the key it had", async () => {
    const state = await world();
    const { machine, client } = state;
    await client.state.snapshot(WORKSPACE_ID);
    machine.impostorKey = (await testWorkspaceKey(8)).keypair;

    const granted = await client.policy.grant(WORKSPACE_ID, GRANT);

    expect(codeOf(granted)).toBe("MACHINE_ANSWER_UNVERIFIED");
    expect(state.freshReadCount).toBe(1);
    // The one request it sent was carried out: an answer that cannot be
    // trusted says nothing of what the machine did.
    expect(
      machine.lines().filter((line) => line.endsWith("/policy/grant")),
    ).toHaveLength(1);
  });

  it("fails the call as unverified when the key answer itself is signed by another key", async () => {
    const state = await world();
    state.machine.impostorKey = (await testWorkspaceKey(8)).keypair;

    const snapshot = await state.client.state.snapshot(WORKSPACE_ID);

    expect(codeOf(snapshot)).toBe("MACHINE_ANSWER_UNVERIFIED");
    expect(state.machine.carried).toEqual([]);
  });
});

describe("a record the tab cannot sign from", () => {
  it.each<{
    name: string;
    secrets: (held: RecordSecrets) => RecordSecrets | null;
    code: string;
  }>([
    {
      name: "that names no answer key",
      secrets: (held) => ({ ssh_private_key: held["ssh_private_key"] }),
      code: "NO_ANSWER_KEY",
    },
    {
      name: "whose answer key is no Ed25519 key",
      secrets: (held) => ({
        ...held,
        doorway_answer_key: "ssh-rsa AAAAB3NzaC1yc2E",
      }),
      code: "NO_ANSWER_KEY",
    },
    {
      name: "that holds no key for the machine",
      secrets: (held) => ({ doorway_answer_key: held["doorway_answer_key"] }),
      code: "NO_SIGNING_KEY",
    },
    {
      name: "whose key is not one this tab can sign with",
      secrets: (held) => ({
        ...held,
        ssh_private_key:
          "-----BEGIN RSA PRIVATE KEY-----\nMIIB\n-----END RSA PRIVATE KEY-----\n",
      }),
      code: "NO_SIGNING_KEY",
    },
    {
      name: "with no encrypted part",
      secrets: () => null,
      code: "NO_SIGNING_KEY",
    },
  ])(
    "refuses for a record $name, and sends nothing",
    async ({ secrets, code }) => {
      const state = await world();
      state.writeSecretsAndList(secrets(state.secrets ?? {}));

      const snapshot = await state.client.state.snapshot(WORKSPACE_ID);

      expect(codeOf(snapshot)).toBe(code);
      expect(state.machine.received).toEqual([]);
    },
  );

  it("refuses with no signing key for a record this tab cannot open", async () => {
    const state = await world();
    state.secretsFailure = {
      ok: false,
      failure: { kind: "LOCKED", message: "Unlock the account." },
    };

    const snapshot = await state.client.state.snapshot(WORKSPACE_ID);

    expect(snapshot).toMatchObject({
      ok: false,
      body: { code: "NO_SIGNING_KEY", detail: "Unlock the account." },
    });
    expect(state.machine.received).toEqual([]);
  });

  it("signs nothing once this tab can no longer open the record, though it read the record's keys before", async () => {
    const state = await world();
    const before = await state.client.state.snapshot(WORKSPACE_ID);
    const receivedBefore = state.machine.received.length;
    state.secretsFailure = {
      ok: false,
      failure: { kind: "LOCKED", message: "Unlock the account." },
    };

    const after = await state.client.state.snapshot(WORKSPACE_ID);

    expect(before.ok).toBe(true);
    expect(after).toMatchObject({
      ok: false,
      body: { code: "NO_SIGNING_KEY", detail: "Unlock the account." },
    });
    expect(state.machine.received).toHaveLength(receivedBefore);
  });
});

describe("the key a record signs with", () => {
  const files = {
    ssh_key: "IMBUE",
    vps_ssh_key: "VPS",
    docker_ssh_key: "DOCKER",
    root_ssh_key: "LIMA",
    modal_ssh_key: "MODAL",
  };

  it.each([
    { layout: "imbue_cloud", key: "IMBUE" },
    { layout: "vps", key: "VPS" },
    { layout: "docker", key: "DOCKER" },
    { layout: "lima", key: "LIMA" },
    { layout: "modal", key: "MODAL" },
  ])("is the root key of the $layout layout", ({ layout, key }) => {
    expect(
      signingKeyPemOf({
        ssh_private_key: "OTHER",
        host_access: { layout, files, pins: {} },
      }),
    ).toBe(key);
  });

  it("is the record's own key where the web created the workspace, which holds no host access", () => {
    expect(signingKeyPemOf({ ssh_private_key: "WEB" })).toBe("WEB");
  });

  it("is the record's own key for an Imbue Cloud layout that holds no file", () => {
    expect(
      signingKeyPemOf({
        ssh_private_key: "SAME",
        host_access: { layout: "imbue_cloud", files: {}, pins: {} },
      }),
    ).toBe("SAME");
  });

  it.each([
    {
      name: "a layout this build does not know",
      hostAccess: { layout: "aws", files, pins: {} },
    },
    {
      name: "a layout whose file is missing",
      hostAccess: { layout: "vps", files: {}, pins: {} },
    },
  ])("is none for $name", ({ hostAccess }) => {
    expect(
      signingKeyPemOf({ ssh_private_key: "OTHER", host_access: hostAccess }),
    ).toBeNull();
  });
});

describe("a workspace whose machine is not reached", () => {
  it("is refused with no machine origin when its share gateway names none, and sends nothing", async () => {
    const state = await world();
    state.originError = new NoMachineOriginError("the gateway names no machine");

    const snapshot = await state.client.state.snapshot(WORKSPACE_ID);

    expect(snapshot).toMatchObject({
      ok: false,
      body: {
        code: "NO_MACHINE_ORIGIN",
        detail: "the gateway names no machine",
      },
    });
    expect(state.machine.received).toEqual([]);
  });

  it.each<{ name: string; arrange: (state: World) => void }>([
    {
      name: "names no answer key",
      arrange: (state) => {
        state.writeSecretsAndList({
          ssh_private_key: state.secrets?.["ssh_private_key"],
        });
      },
    },
    {
      name: "cannot be opened",
      arrange: (state) => {
        state.secretsFailure = {
          ok: false,
          failure: { kind: "LOCKED", message: "Unlock the account." },
        };
      },
    },
  ])(
    "is refused with no machine origin, and not for its record, when the record $name as well",
    async ({ arrange }) => {
      const state = await world();
      state.originError = new NoMachineOriginError("the workspace has no web access");
      arrange(state);

      const snapshot = await state.client.state.snapshot(WORKSPACE_ID);

      expect(codeOf(snapshot)).toBe("NO_MACHINE_ORIGIN");
    },
  );

  it("is refused with no machine origin when its gateway stops naming one before the request is sent", async () => {
    const state = await world();
    state.fetchError = new NoMachineOriginError("the gateway names no machine");

    const snapshot = await state.client.state.snapshot(WORKSPACE_ID);

    expect(snapshot).toMatchObject({
      ok: false,
      body: {
        code: "NO_MACHINE_ORIGIN",
        detail: "the gateway names no machine",
      },
    });
  });

  it("is refused as not reached when its machine origin cannot be asked for", async () => {
    const state = await world();
    state.originError = new Error("The workspace is not answering.");

    const snapshot = await state.client.state.snapshot(WORKSPACE_ID);

    expect(snapshot).toMatchObject({
      ok: false,
      body: {
        code: "MACHINE_NOT_REACHED",
        detail: "The workspace is not answering.",
      },
    });
    expect(state.machine.received).toEqual([]);
  });

  it.each<{ name: string; arrange: (state: World) => void }>([
    {
      name: "the workspace does not answer",
      arrange: (state) => {
        state.fetchError = new Error("The workspace is not answering.");
      },
    },
    {
      name: "the listener is closed, and the gateway answers for itself",
      arrange: (state) => {
        state.machine.isClosed = true;
      },
    },
    {
      name: "the listener fails inside, and answers a bare status with nothing signed",
      arrange: (state) => {
        state.machine.isFailing = true;
      },
    },
  ])("is refused as not reached when $name", async ({ arrange }) => {
    const state = await world();
    arrange(state);

    const revoked = await state.client.policy.revoke(WORKSPACE_ID, {
      service: "slack",
      account: "",
    });

    expect(codeOf(revoked)).toBe("MACHINE_NOT_REACHED");
    expect(state.machine.carried).toEqual([]);
  });

  it("is asked for its status again by the next operation", async () => {
    const state = await world();
    state.machine.isClosed = true;
    await state.client.state.snapshot(WORKSPACE_ID);
    state.machine.isClosed = false;

    const snapshot = await state.client.state.snapshot(WORKSPACE_ID);

    expect(snapshot.ok).toBe(true);
  });
});

describe("the sender's own refusals", () => {
  it.each(WEB_SENDER_CODES)(
    "%s reads as a sentence of the page's own, never as the refusal's",
    (code) => {
      const failure = machineFailure(SAVE_CHANGE, {
        status: 502,
        body: { code, error: "A sentence for the log.", detail: null },
        answeredBy: "upstream",
      });

      expect(failure.code).toBe(code);
      expect(failure.error.message).not.toBe(SAVE_CHANGE.generalSentence);
      expect(failure.error.message).not.toContain("A sentence for the log.");
    },
  );

  // The sender never hands back the refusal for a path the listener does not
  // serve: it reads one as the machine not reached.
  it.each([
    "MACHINE_NOT_REACHED",
    "MACHINE_ANSWER_UNVERIFIED",
    ...SIGNED_REFUSAL_CODES.filter((code) => code !== "NOT_FOUND"),
  ])(
    "%s leaves a change unconfirmed",
    (code) => {
      expect(isChangeUnconfirmedCode(code)).toBe(true);
    },
  );
});

describe("the browser a machine keeps between sign-ins", () => {
  const KEY = bytesToBase64(new Uint8Array(32).fill(7));

  it("is handed out under the key the tab names, with the owner's choice about keeping one", async () => {
    const { machine, client } = await world();
    machine.browserStateChoice = "KEEP";
    machine.browserState = "c3RhdGU=";

    const exported = await client.browserState.export(WORKSPACE_ID, {
      key: KEY,
    });

    expect(exported).toEqual({
      ok: true,
      status: 200,
      body: { choice: "KEEP", browser_state: "c3RhdGU=", is_trimmed: false },
    });
    expect(
      machine.carried.map((each) => [each.path, each.body]),
    ).toContainEqual(["/doorway/v1/browser-state/export", { key: KEY }]);
  });

  it("is taken back in place of the one the machine had, and given up when none is sent", async () => {
    const { machine, client } = await world();

    const kept = await client.browserState.import(WORKSPACE_ID, {
      key: KEY,
      browser_state: "bmV3",
    });
    const given = machine.browserState;
    const forgotten = await client.browserState.import(WORKSPACE_ID, {
      key: KEY,
      browser_state: null,
    });

    expect(kept).toMatchObject({
      ok: true,
      body: { choice: "KEEP", snapshot: machine.snapshot },
    });
    expect(given).toBe("bmV3");
    expect(forgotten).toMatchObject({ ok: true, body: { choice: "DISCARD" } });
    expect(machine.browserState).toBeNull();
    // The member is sent as null, and never left out: a body that names none is refused.
    expect(machine.carried[machine.carried.length - 1].body).toEqual({
      key: KEY,
      browser_state: null,
    });
  });

  it("is refused by a machine whose doorway serves neither operation, as any operation it does not name", async () => {
    const { machine, client } = await world();
    machine.operations = machine.operations.filter(
      (operation) => !operation.startsWith("browser-state."),
    );

    const exported = await client.browserState.export(WORKSPACE_ID, {
      key: KEY,
    });

    expect(codeOf(exported)).toBe("OPERATION_NOT_SERVED");
    expect(machine.lines()).not.toContain(
      "POST /doorway/v1/browser-state/export",
    );
  });
});

describe("the requests group on the web", () => {
  it("reads one request from its machine, as one the machine keeps, under the workspace's name and colour", async () => {
    const { machine, client } = await world();
    machine.pending = [machineRequest({ devices: "*" })];

    const read = await client.requests.get(WORKSPACE_ID, "req-1");

    expect(read).toEqual({
      ok: true,
      status: 200,
      body: {
        request: {
          request_id: "req-1",
          workspace_id: WORKSPACE_ID,
          workspace_name: "Alpha",
          workspace_accent: "#3c3d06",
          agent_id: "agent-chat",
          kind: "predefined",
          payload: { scope: "slack-api", permissions: ["slack-chat-read"] },
          rationale: "I need to read the channel.",
          created_at: "2026-11-25T11:00:00.000Z",
          refusal_notice: null,
          is_kept_on_machine: true,
          devices: "*",
        },
        detail: null,
      },
    });
  });

  it("refuses a request its machine does not hold as unknown", async () => {
    const { client } = await world();

    const read = await client.requests.get(WORKSPACE_ID, "req-gone");

    expect(read).toMatchObject({
      ok: false,
      status: 404,
      body: { code: "UNKNOWN_REQUEST" },
    });
  });

  it("lists what was last read of every machine, newest first, and sends nothing to list it", async () => {
    const { machine, client } = await world();
    machine.pending = [
      machineRequest({
        request_id: "req-old",
        created_at: "2026-11-29T09:00:00.000Z",
      }),
      machineRequest({
        request_id: "req-new",
        created_at: "2026-11-29T11:00:00.000Z",
      }),
    ];
    const before = await client.requests.list();
    await client.requests.listKept(WORKSPACE_ID);
    const sentBefore = machine.received.length;

    const listed = await client.requests.list();

    expect(before).toMatchObject({ ok: true, body: { requests: [] } });
    expect(
      listed.ok && listed.body.requests.map((request) => request.request_id),
    ).toEqual(["req-new", "req-old"]);
    expect(
      listed.ok &&
        listed.body.requests.every((request) => request.is_kept_on_machine),
    ).toBe(true);
    expect(machine.received).toHaveLength(sentBefore);
  });

  it("drops a request from what it lists as soon as the machine recorded its verdict", async () => {
    const { machine, client, book } = await world();
    machine.pending = [machineRequest()];
    await client.requests.listKept(WORKSPACE_ID);

    const resolved = await client.requests.resolveKept(WORKSPACE_ID, {
      request_id: "req-1",
      verdict: "DENIED",
    });

    expect(resolved.ok).toBe(true);
    expect(book.pending()).toEqual([]);
    expect(machine.resolved).toMatchObject([
      { request_id: "req-1", verdict: "DENIED" },
    ]);
  });

  it("drops a request from what it lists as soon as the machine granted it for a number of requests", async () => {
    const { machine, client, book } = await world();
    machine.pending = [machineRequest()];
    await client.requests.listKept(WORKSPACE_ID);

    const granted = await client.requests.grantKeptLimited(WORKSPACE_ID, {
      request_id: "req-1",
      grant: { scope: "slack-api", account: "", permissions: ["slack-chat-read"] },
      use_limit: 1,
    });

    expect(granted.ok).toBe(true);
    expect(book.pending()).toEqual([]);
    expect(machine.resolved).toMatchObject([{ request_id: "req-1", verdict: "GRANTED" }]);
  });

  it.each([
    ["has a verdict another client gave first", "REQUEST_RESOLVED", true],
    ["is kept by the machine no more", "UNKNOWN_REQUEST", false],
  ])(
    "drops a request from what it lists when the machine refuses its verdict because it %s",
    async (_why, code, isVerdictRecorded) => {
      const { machine, client, book } = await world();
      const request = machineRequest();
      machine.pending = [request];
      await client.requests.listKept(WORKSPACE_ID);
      // What another client's answer leaves on the machine, which the tab has
      // not read since.
      machine.pending = [];
      if (isVerdictRecorded)
        machine.resolved = [
          {
            request_id: request.request_id,
            agent_id: request.agent_id,
            kind: request.kind,
            verdict: "GRANTED",
            resolved_at: "2026-11-29T11:30:00.000Z",
          },
        ];
      const heldBefore = book.pending().map((held) => held.request.request_id);

      const resolved = await client.requests.resolveKept(WORKSPACE_ID, {
        request_id: request.request_id,
        verdict: "DENIED",
      });

      expect(heldBefore).toEqual([request.request_id]);
      expect(codeOf(resolved)).toBe(code);
      expect(book.pending()).toEqual([]);
    },
  );

  it("keeps a request with a verdict out of what it lists when a read from before the verdict answers after it", async () => {
    const { machine, client, book } = await world();
    machine.pending = [machineRequest()];
    await client.requests.listKept(WORKSPACE_ID);
    const answerFromBeforeTheVerdict: InnerAnswer = {
      status: 200,
      body: { pending: machine.pending, resolved: [] },
    };
    let answerTheRead: () => void = () => undefined;
    const isReadAnswered = new Promise<void>((resolve) => {
      answerTheRead = resolve;
    });
    machine.onOperation = async (inner) => {
      if (inner.path !== "/doorway/v1/requests") return null;
      await isReadAnswered;
      return answerFromBeforeTheVerdict;
    };
    const reading = client.requests.listKept(WORKSPACE_ID);

    const resolved = await client.requests.resolveKept(WORKSPACE_ID, {
      request_id: "req-1",
      verdict: "DENIED",
    });
    answerTheRead();
    const read = await reading;

    expect(resolved.ok).toBe(true);
    expect(
      read.ok && read.body.pending.map((request) => request.request_id),
    ).toEqual(["req-1"]);
    expect(book.pending()).toEqual([]);
  });

  it("answers the verdicts of a workspace's requests as its chat reads them", async () => {
    const { machine, client } = await world();
    machine.resolved = [
      {
        request_id: "req-a",
        agent_id: "agent-chat",
        kind: "predefined",
        verdict: "GRANTED",
        resolved_at: "2026-11-29T10:00:00Z",
      },
      {
        request_id: "req-b",
        agent_id: "agent-chat",
        kind: "predefined",
        verdict: "DENIED",
        resolved_at: "2026-11-29T10:01:00Z",
      },
      {
        request_id: "req-c",
        agent_id: "agent-chat",
        kind: "predefined",
        verdict: "EXPIRED",
        resolved_at: "2026-11-29T10:02:00Z",
      },
    ];

    const resolutions = await client.requests.resolutions(WORKSPACE_ID);

    expect(resolutions).toEqual({
      ok: true,
      status: 200,
      body: {
        resolutions: [
          { request_id: "req-a", resolution: "granted" },
          { request_id: "req-b", resolution: "denied" },
        ],
      },
    });
  });

  it("offers no verdict for the user's computer to record, and no grant or denial of a computer's own feature", async () => {
    const { machine, client } = await world();

    const answers = await Promise.all([
      client.requests.resolve(WORKSPACE_ID, "req-1", {
        verdict: "DENIED",
        notice: "",
      }),
      client.requests.grant("req-1", new FormData()),
      client.requests.deny("req-1"),
    ]);

    expect(answers.map((answer) => answer.status)).toEqual([0, 0, 0]);
    expect(machine.received).toEqual([]);
  });

  it("holds a machine's requests for one poll it goes unread in, and none after that", async () => {
    const { machine, client, book } = await world();
    machine.pending = [machineRequest()];
    await client.requests.listKept(WORKSPACE_ID);

    book.notePollEnded(new Set());
    const afterOne = book.pending().length;
    book.notePollEnded(new Set());

    expect(afterOne).toBe(1);
    expect(book.pending()).toEqual([]);
  });
});
