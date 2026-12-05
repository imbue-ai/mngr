// What the web's gate makes of the connector's gate on the account's
// desktops: an account used recently from a desktop too old for the web is
// kept out, before its data key is asked for; one whose desktops are current
// opens as before. What the connector judges is its own (client_sightings.py).

import { describe, expect, it, vi } from "vitest";
import type { ClientResult } from "../../result";
import type { AccountWebAccess } from "../../connector/webAccess";
import { createWebAccess } from "./access";
import type { DataKeyStore } from "./dataKey";
import type { SessionRead, WebSession } from "./session";

const ACCOUNT = "user-1";
const SIGNED_IN: SessionRead = {
  kind: "SIGNED_IN",
  account: {
    user_id: ACCOUNT,
    email: "owner@example.com",
    is_email_verified: true,
    display_name: null,
    profile_picture_url: null,
  },
};
const ALLOWED: AccountWebAccess = {
  is_allowed: true,
  minimum_desktop_version: "0.11.0",
  window_days: 14,
  blocking_clients: [],
};
const REFUSED: AccountWebAccess = {
  is_allowed: false,
  minimum_desktop_version: "0.11.0",
  window_days: 14,
  blocking_clients: [
    {
      client: "minds/0.10.8 imbue-cloud-plugin/0.10.8",
      version: "0.10.8",
      last_seen_at: "2026-12-03T18:02:11Z",
    },
    {
      client: "minds/0.10.6",
      version: "0.10.6",
      last_seen_at: "2026-11-28T09:00:00Z",
    },
  ],
};

function gateOver(
  webAccess: ClientResult<AccountWebAccess>,
  read: SessionRead = SIGNED_IN,
) {
  const loadForAccount = vi.fn(() =>
    Promise.resolve({
      ok: true as const,
      status: 200,
      body: { key: new Uint8Array(32), state: "DEFAULT" as const },
    }),
  );
  const forget = vi.fn(() => Promise.resolve());
  const webAccessRead = vi.fn(() => Promise.resolve(webAccess));
  const gate = createWebAccess(
    {
      read: () => Promise.resolve(read),
      signInUrl: () => "/login",
      verifyEmailUrl: () => "/check-inbox",
    } as unknown as WebSession,
    {
      loadForAccount,
      forget,
    } as unknown as DataKeyStore,
    () => undefined,
    { read: webAccessRead },
  );
  return { gate, loadForAccount, forget, webAccessRead };
}

describe("the web's account gate and the account's desktops", () => {
  it("keeps out an account used recently from a desktop too old for the web, naming each desktop, and asks for no key", async () => {
    const { gate, loadForAccount } = gateOver({
      ok: true,
      status: 200,
      body: REFUSED,
    });

    expect(await gate.read()).toEqual({
      kind: "DESKTOP_TOO_OLD",
      minimumDesktopVersion: "0.11.0",
      blockingClients: [
        { version: "0.10.8", lastSeenAt: "2026-12-03T18:02:11Z" },
        { version: "0.10.6", lastSeenAt: "2026-11-28T09:00:00Z" },
      ],
    });
    expect(loadForAccount).not.toHaveBeenCalled();
  });

  it("opens an account whose desktops are all current", async () => {
    const { gate, loadForAccount } = gateOver({
      ok: true,
      status: 200,
      body: ALLOWED,
    });

    expect(await gate.read()).toEqual({ kind: "OPEN", accountId: ACCOUNT });
    expect(loadForAccount).toHaveBeenCalledWith(ACCOUNT);
  });

  it("asks nothing of the desktops for a browser that is signed out or unverified", async () => {
    const signedOut = gateOver(
      { ok: true, status: 200, body: REFUSED },
      { kind: "SIGNED_OUT" },
    );
    const unverified = gateOver(
      { ok: true, status: 200, body: REFUSED },
      {
        kind: "SIGNED_IN",
        account: { ...SIGNED_IN.account, is_email_verified: false },
      },
    );

    expect((await signedOut.gate.read()).kind).toBe("SIGNED_OUT");
    expect((await unverified.gate.read()).kind).toBe("UNVERIFIED");
    expect(signedOut.webAccessRead).not.toHaveBeenCalled();
    expect(unverified.webAccessRead).not.toHaveBeenCalled();
  });

  it("takes a session the connector no longer knows at the gate as a sign-out, and forgets the device's keys", async () => {
    const { gate, forget, loadForAccount } = gateOver({
      ok: false,
      status: 401,
      body: { detail: { code: "unauthorised", message: "Sign in first." } },
      answeredBy: "upstream",
    });

    expect(await gate.read()).toEqual({
      kind: "SIGNED_OUT",
      signInUrl: "/login",
    });
    expect(forget).toHaveBeenCalledTimes(1);
    expect(loadForAccount).not.toHaveBeenCalled();
  });

  it("says the account could not be reached when the connector does not answer the gate", async () => {
    const { gate } = gateOver({
      ok: false,
      status: 503,
      body: {
        detail: { code: "internal_error", message: "The gate is down." },
      },
      answeredBy: "upstream",
    });

    expect(await gate.read()).toEqual({
      kind: "UNREACHABLE",
      detail: "The gate is down.",
    });
  });
});
