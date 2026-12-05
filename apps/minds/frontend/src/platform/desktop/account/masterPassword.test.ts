// The desktop's master password group over a backend that records what it is
// sent: which route each method calls and with what, and how each answer of
// the backend's reads.

import { describe, expect, it } from "vitest";
import { jsonResponse } from "../../../testing";
import type {
  AccountMasterPassword,
  MasterPasswordRefusalKind,
} from "../../account/masterPassword";
import { RecordingBackend } from "../recordingBackend.testing";
import { createDesktopMasterPassword } from "./masterPassword";

const ACCOUNT = "user-1/with a slash";
const BASE = "/ui/api/accounts/user-1%2Fwith%20a%20slash/master-password";

const SHED = {
  kind: "WORKSPACE",
  id: "agent-shed",
  name: "shed",
  is_destroyed: true,
};
const CONNECTION = {
  kind: "CONNECTION",
  id: "conn-1",
  name: "my aws",
  is_destroyed: false,
};

function desktop(answer: () => Response): {
  masterPassword: AccountMasterPassword;
  backend: RecordingBackend;
} {
  const backend = new RecordingBackend();
  backend.answer = answer;
  return {
    masterPassword: createDesktopMasterPassword(backend.transport),
    backend,
  };
}

// Every refusal the backend answers, with the status it answers it under.
const REFUSALS: [MasterPasswordRefusalKind, number][] = [
  ["PASSWORD_TOO_SHORT", 400],
  ["WRONG_PASSWORD", 403],
  ["LOCKED", 409],
  ["KEY_NOT_CURRENT", 409],
  ["ALREADY_SET", 409],
  ["NOT_SET", 409],
  ["REMOVAL_BLOCKED", 409],
  ["BLOBS_KEPT_CHANGING", 409],
  ["DAMAGED_KEY_BUNDLE", 422],
  ["DEFAULT_KEY_UNAVAILABLE", 503],
  ["REQUEST_FAILED", 502],
];

describe("reading an account's master password on the desktop", () => {
  it.each([
    ["NOT_SET", { state: "NOT_SET" }],
    ["LOCKED", { state: "LOCKED" }],
    ["REMOVED_ELSEWHERE", { state: "REMOVED_ELSEWHERE" }],
  ])("reads %s from the account's own route", async (state, expected) => {
    const { masterPassword, backend } = desktop(() =>
      jsonResponse({ state, removal_blockers: [] }),
    );

    expect(await masterPassword.read(ACCOUNT)).toEqual({
      ok: true,
      value: expected,
    });
    expect(backend.sent).toEqual([
      { method: "GET", path: BASE, credentials: "same-origin" },
    ]);
  });

  it("reads a master password that is set with what stands in the way of removing it", async () => {
    const { masterPassword } = desktop(() =>
      jsonResponse({ state: "SET", removal_blockers: [CONNECTION, SHED] }),
    );

    expect(await masterPassword.read(ACCOUNT)).toEqual({
      ok: true,
      value: {
        state: "SET",
        removalBlockers: [
          {
            kind: "CONNECTION",
            id: "conn-1",
            name: "my aws",
            isDestroyed: false,
          },
          {
            kind: "WORKSPACE",
            id: "agent-shed",
            name: "shed",
            isDestroyed: true,
          },
        ],
      },
    });
  });

  it("leaves out an entry that is no blocker, and reads one that says nothing of being destroyed as not destroyed", async () => {
    const { masterPassword } = desktop(() =>
      jsonResponse({
        state: "SET",
        removal_blockers: [
          { kind: "DOCUMENT", id: "later/doc", name: "later/doc" },
          { kind: "SOMETHING_NEWER", id: "x", name: "x" },
          "not an entry",
        ],
      }),
    );

    expect(await masterPassword.read(ACCOUNT)).toEqual({
      ok: true,
      value: {
        state: "SET",
        removalBlockers: [
          {
            kind: "DOCUMENT",
            id: "later/doc",
            name: "later/doc",
            isDestroyed: false,
          },
        ],
      },
    });
  });

  it.each([
    ["a state this build does not know", { state: "HALF_SET" }],
    ["no state", {}],
    ["no JSON object", "ok"],
  ])("reports an answer with %s as a failed request", async (_name, body) => {
    const { masterPassword } = desktop(() => jsonResponse(body));

    expect(await masterPassword.read(ACCOUNT)).toMatchObject({
      ok: false,
      refusal: {
        kind: "REQUEST_FAILED",
        message: "The app answered with something this page cannot read.",
        outcome: { status: 200 },
      },
    });
  });
});

describe("changing an account's master password on the desktop", () => {
  it("posts a set, a change and an unlock to their routes with the password alone, as typed", async () => {
    const { masterPassword, backend } = desktop(() =>
      jsonResponse({ state: "SET", removal_blockers: [] }),
    );
    const password = "  pässword 🔑 ";

    expect(await masterPassword.set(ACCOUNT, password)).toEqual({
      ok: true,
      value: null,
    });
    expect(await masterPassword.change(ACCOUNT, password)).toEqual({
      ok: true,
      value: null,
    });
    expect(await masterPassword.unlock(ACCOUNT, password, true)).toEqual({
      ok: true,
      value: null,
    });

    expect(backend.sent).toEqual(
      ["/set", "/change", "/unlock"].map((operation) => ({
        method: "POST",
        path: `${BASE}${operation}`,
        body: { password },
        credentials: "same-origin",
        contentType: "application/json",
      })),
    );
  });

  it("sends the same unlock whether or not the key is to be remembered: the backend keeps it on the device", async () => {
    const { masterPassword, backend } = desktop(() =>
      jsonResponse({ state: "SET", removal_blockers: [] }),
    );

    await masterPassword.unlock(ACCOUNT, "hunter22", true);
    await masterPassword.unlock(ACCOUNT, "hunter22", false);

    expect(backend.sent[0]).toEqual(backend.sent[1]);
  });

  it("posts the confirmation of a removal made elsewhere with no body", async () => {
    const { masterPassword, backend } = desktop(() =>
      jsonResponse({ state: "NOT_SET", removal_blockers: [] }),
    );

    expect(await masterPassword.confirmRemoval(ACCOUNT)).toEqual({
      ok: true,
      value: null,
    });
    expect(backend.sent).toEqual([
      {
        method: "POST",
        path: `${BASE}/confirm-removal`,
        credentials: "same-origin",
      },
    ]);
  });

  it("posts a removal with no body", async () => {
    const { masterPassword, backend } = desktop(() =>
      jsonResponse({ state: "NOT_SET", removal_blockers: [] }),
    );

    expect(await masterPassword.remove(ACCOUNT)).toEqual({
      ok: true,
      value: null,
    });
    expect(backend.sent).toEqual([
      { method: "POST", path: `${BASE}/remove`, credentials: "same-origin" },
    ]);
  });
});

describe("a refusal of the desktop's backend", () => {
  it.each(REFUSALS)(
    "%s is read as that kind, with the backend's sentence",
    async (kind, status) => {
      const { masterPassword } = desktop(() =>
        jsonResponse(
          { refusal: kind, error: `why: ${kind}`, removal_blockers: [SHED] },
          status,
        ),
      );
      const blocked = {
        removalBlockers: [
          {
            kind: "WORKSPACE",
            id: "agent-shed",
            name: "shed",
            isDestroyed: true,
          },
        ],
      };
      const failed = {
        outcome: {
          status,
          body: { refusal: kind, error: `why: ${kind}` },
          answeredBy: "backend",
        },
      };
      const expected = {
        ok: false,
        refusal: {
          kind,
          message: `why: ${kind}`,
          ...(kind === "REMOVAL_BLOCKED" ? blocked : {}),
        },
      };

      for (const refused of [
        await masterPassword.read(ACCOUNT),
        await masterPassword.set(ACCOUNT, "hunter22"),
        await masterPassword.change(ACCOUNT, "hunter22"),
        await masterPassword.remove(ACCOUNT),
        await masterPassword.unlock(ACCOUNT, "hunter22", false),
      ]) {
        if (kind === "REQUEST_FAILED")
          expect(refused).toMatchObject({
            ...expected,
            refusal: { ...expected.refusal, ...failed },
          });
        else expect(refused).toEqual(expected);
      }
    },
  );

  it("covers every kind a page can be told", () => {
    const told: Record<MasterPasswordRefusalKind, true> = {
      PASSWORD_TOO_SHORT: true,
      WRONG_PASSWORD: true,
      LOCKED: true,
      KEY_NOT_CURRENT: true,
      ALREADY_SET: true,
      NOT_SET: true,
      REMOVAL_BLOCKED: true,
      BLOBS_KEPT_CHANGING: true,
      DEFAULT_KEY_UNAVAILABLE: true,
      DAMAGED_KEY_BUNDLE: true,
      REQUEST_FAILED: true,
    };

    expect(REFUSALS.map(([kind]) => kind).sort()).toEqual(
      Object.keys(told).sort(),
    );
  });

  it.each([
    [401, { error: "Not authenticated" }, "Not authenticated"],
    [
      404,
      { error: "No signed-in account has that id" },
      "No signed-in account has that id",
    ],
    [400, { error: "Invalid JSON body" }, "Invalid JSON body"],
    [
      503,
      { error: "Sync is unavailable in this configuration" },
      "Sync is unavailable in this configuration",
    ],
    [409, { refusal: "SOMETHING_NEWER", error: "newer" }, "newer"],
    [500, "Internal Server Error", "The request failed (HTTP 500)."],
  ])(
    "reads a %d that names no refusal this build knows as a failed request",
    async (status, body, message) => {
      const { masterPassword } = desktop(() =>
        typeof body === "string"
          ? new Response(body, { status })
          : jsonResponse(body, status),
      );

      expect(await masterPassword.set(ACCOUNT, "hunter22")).toMatchObject({
        ok: false,
        refusal: { kind: "REQUEST_FAILED", message, outcome: { status } },
      });
    },
  );

  it("reads a request nothing answered as a failed request that says the app was not reached", async () => {
    const { masterPassword } = desktop(() => {
      throw new TypeError("Failed to fetch");
    });

    expect(await masterPassword.unlock(ACCOUNT, "hunter22", false)).toEqual({
      ok: false,
      refusal: {
        kind: "REQUEST_FAILED",
        message: "Could not reach the app server.",
        outcome: {
          ok: false,
          status: 0,
          body: { error: "Could not reach the app server." },
          answeredBy: "nobody",
        },
      },
    });
  });
});
