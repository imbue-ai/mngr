// The gate's page, drawn from a model whose state the test sets: which of its
// faces is shown, where the sign-in link leads, and what its form hands on.

import { describe, expect, it, vi } from "vitest";
import { AccountGateModel } from "../../models/accountGate";
import type { AccountGateState } from "../../models/accountGate";
import { CONFIRM_REMOVAL_LABEL } from "../../models/masterPassword";
import type { MasterPasswordResult } from "../../platform/account/masterPassword";
import type { PlatformAdapter } from "../../platform/adapter";
import { allText, attrsOf, byId, renderRoot, required } from "../../testing";
import { AccountGate } from "./AccountGate";

const SIGN_IN_URL = "/login?next=%2Fweb%2Fsettings";
const LOCKED: AccountGateState = {
  kind: "LOCKED",
  accountId: "user-1",
  email: "owner@example.com",
};

function gateIn(state: AccountGateState): {
  model: AccountGateModel;
  unlock: ReturnType<typeof vi.fn>;
  confirmRemoval: ReturnType<typeof vi.fn>;
} {
  const unlock = vi.fn((): Promise<MasterPasswordResult<null>> =>
    Promise.resolve({
      ok: false,
      refusal: { kind: "WRONG_PASSWORD", message: "Wrong master password." },
    }),
  );
  const confirmRemoval = vi.fn((): Promise<MasterPasswordResult<null>> =>
    Promise.resolve({
      ok: false,
      refusal: {
        kind: "DEFAULT_KEY_UNAVAILABLE",
        message: "The account's key could not be had just now.",
      },
    }),
  );
  const platform = {
    account: { masterPassword: { unlock, confirmRemoval } },
  } as unknown as PlatformAdapter;
  const model = new AccountGateModel(platform, () => undefined);
  model.state = state;
  return { model, unlock, confirmRemoval };
}

describe("the account gate's page", () => {
  it("shows a signed-out browser a link to the sign-in page that names where it came from, and no form", () => {
    const { model } = gateIn({ kind: "SIGNED_OUT", signInUrl: SIGN_IN_URL });

    const page = renderRoot(AccountGate, { model });

    expect(attrsOf(required(byId(page, "account-gate-sign-in"))).href).toBe(
      SIGN_IN_URL,
    );
    expect(byId(page, "account-gate-form")).toBeUndefined();
  });

  it("asks a locked account for its master password in a form, and hands the form's password to the model", async () => {
    const { model, unlock } = gateIn(LOCKED);
    model.password = "hunter22";
    model.isRemembered = true;

    const page = renderRoot(AccountGate, { model });

    expect(allText(page)).toContain("owner@example.com");
    expect(
      attrsOf(required(byId(page, "account-gate-password"))),
    ).toMatchObject({ type: "password", autocomplete: "current-password" });
    expect(byId(page, "account-gate-sign-in")).toBeUndefined();

    const preventDefault = vi.fn();
    (
      attrsOf(required(byId(page, "account-gate-form"))).onsubmit as (
        event: unknown,
      ) => void
    )({ preventDefault });
    await vi.waitFor(() => expect(model.error).toBe("Wrong master password."));

    // The page takes the submit itself, so the browser posts the form nowhere.
    expect(preventDefault).toHaveBeenCalledTimes(1);
    expect(unlock).toHaveBeenCalledWith("user-1", "hunter22", true);
    expect(
      attrsOf(
        required(
          byId(renderRoot(AccountGate, { model }), "account-gate-error"),
        ),
      ).role,
    ).toBe("alert");
  });

  it("offers to remember the key on this device where a master password is entered, and nowhere else", () => {
    const locked = renderRoot(AccountGate, { model: gateIn(LOCKED).model });
    const others = [
      { kind: "LOADING" },
      { kind: "SIGNED_OUT", signInUrl: SIGN_IN_URL },
      { kind: "UNREACHABLE", detail: "down" },
    ] satisfies AccountGateState[];

    expect(attrsOf(required(byId(locked, "account-gate-remember"))).type).toBe(
      "checkbox",
    );
    expect(allText(locked)).toContain("Remember on this device");
    for (const state of others) {
      const page = renderRoot(AccountGate, { model: gateIn(state).model });
      expect(byId(page, "account-gate-remember")).toBeUndefined();
      expect(allText(page)).not.toContain("Remember on this device");
    }
  });

  it("has no form that sets a master password, and makes no claim about what Imbue can read of a workspace", () => {
    const page = renderRoot(AccountGate, { model: gateIn(LOCKED).model });

    expect(byId(page, "account-gate-confirm")).toBeUndefined();
    expect(allText(page)).not.toContain("Set a master password");
    expect(allText(page)).not.toContain("cannot read");
    expect(allText(page)).toContain(
      "The synced keys of owner@example.com are encrypted with your master password, which Imbue never sees.",
    );
  });

  it("tells an account whose address is not verified to follow its link, and links to the page that waits for it", () => {
    const verifyUrl = "/check-inbox?next=%2Fweb%2Fsettings";
    const { model } = gateIn({
      kind: "UNVERIFIED",
      email: "owner@example.com",
      verifyUrl,
    });
    const root = renderRoot(AccountGate, { model });

    expect(allText(byId(root, "account-gate-unverified"))).toContain(
      "owner@example.com",
    );
    expect(attrsOf(required(byId(root, "account-gate-verify"))).href).toBe(
      verifyUrl,
    );
    expect(byId(root, "account-gate-form")).toBeUndefined();
    expect(byId(root, "account-gate-sign-in")).toBeUndefined();
  });

  it("tells an account used from a desktop too old for the web which one and when, and offers to ask again", async () => {
    const read = vi.fn(() => Promise.resolve());
    const { model } = gateIn({
      kind: "DESKTOP_TOO_OLD",
      minimumDesktopVersion: "0.11.0",
      blockingClients: [
        { version: "0.10.8", lastSeenAt: "2026-12-03T12:00:00Z" },
      ],
    });
    model.read = read;

    const page = renderRoot(AccountGate, { model });

    expect(allText(page)).toContain(
      "Update Imbue Studio on your other computers first.",
    );
    expect(allText(required(byId(page, "account-gate-desktops")))).toBe(
      "This account was used from Imbue Studio 0.10.8 on December 3.",
    );
    expect(allText(required(byId(page, "account-gate-minimum")))).toBe(
      "The web needs every computer you use this account from to run Imbue Studio 0.11.0 or later, so that they all understand the same workspaces. Open Imbue Studio there and let it update, then try again.",
    );
    expect(byId(page, "account-gate-form")).toBeUndefined();
    expect(byId(page, "account-gate-sign-in")).toBeUndefined();

    (
      attrsOf(required(byId(page, "account-gate-try-again"))).onclick as (
        event: unknown,
      ) => void
    )({});
    await vi.waitFor(() => expect(read).toHaveBeenCalledTimes(1));
  });

  it("tells an account from before the web was open to open the app first, names no computer, and offers to ask again", async () => {
    const read = vi.fn(() => Promise.resolve());
    const { model } = gateIn({
      kind: "DESKTOP_REQUIRED",
      minimumDesktopVersion: "0.11.0",
    });
    model.read = read;

    const page = renderRoot(AccountGate, { model });

    expect(allText(page)).toContain(
      "Open Imbue Studio on your computer first.",
    );
    expect(allText(required(byId(page, "account-gate-minimum")))).toBe(
      "The web needs every computer you use this account from to run Imbue Studio 0.11.0 or later. Open the app, let it update, then try again.",
    );
    expect(byId(page, "account-gate-desktops")).toBeUndefined();
    expect(byId(page, "account-gate-form")).toBeUndefined();

    (
      attrsOf(required(byId(page, "account-gate-try-again"))).onclick as (
        event: unknown,
      ) => void
    )({});
    await vi.waitFor(() => expect(read).toHaveBeenCalledTimes(1));
  });

  it("lists every desktop that keeps the web closed when there is more than one", () => {
    const { model } = gateIn({
      kind: "DESKTOP_TOO_OLD",
      minimumDesktopVersion: "0.11.0",
      blockingClients: [
        { version: "0.10.8", lastSeenAt: "2026-12-03T12:00:00Z" },
        { version: "0.10.6", lastSeenAt: "2026-11-28T12:00:00Z" },
      ],
    });

    const page = renderRoot(AccountGate, { model });

    expect(allText(page)).toContain(
      "This account was used from these computers:",
    );
    const listed = required(byId(page, "account-gate-desktops"));
    expect(allText(listed)).toContain("Imbue Studio 0.10.8 on December 3");
    expect(allText(listed)).toContain("Imbue Studio 0.10.6 on November 28");
  });

  it("tells an account whose master password is no longer stored so, asks for no password, and hands a confirmation to the model", async () => {
    const { model, confirmRemoval } = gateIn({
      kind: "MASTER_PASSWORD_REMOVED",
      accountId: "user-1",
      email: "owner@example.com",
    });

    const page = renderRoot(AccountGate, { model });

    expect(allText(byId(page, "account-gate-removed"))).toContain(
      "owner@example.com",
    );
    expect(byId(page, "account-gate-form")).toBeUndefined();
    expect(byId(page, "account-gate-password")).toBeUndefined();
    expect(allText(byId(page, "account-gate-confirm-removal"))).toBe(
      CONFIRM_REMOVAL_LABEL,
    );

    (
      attrsOf(required(byId(page, "account-gate-confirm-removal")))
        .onclick as () => void
    )();
    await vi.waitFor(() =>
      expect(model.error).toBe("The account's key could not be had just now."),
    );

    expect(confirmRemoval).toHaveBeenCalledWith("user-1");
    expect(
      attrsOf(
        required(
          byId(renderRoot(AccountGate, { model }), "account-gate-error"),
        ),
      ).role,
    ).toBe("alert");
  });

  it("says why the account could not be reached, and offers to ask again", () => {
    const { model } = gateIn({
      kind: "UNREACHABLE",
      detail: "Imbue Studio could not be reached.",
    });

    const page = renderRoot(AccountGate, { model });

    expect(allText(page)).toContain("Imbue Studio could not be reached.");
    expect(allText(page)).toContain("Try again");
    expect(byId(page, "account-gate-form")).toBeUndefined();
  });
});
