// The gate's page, drawn from a model whose state the test sets: which of its
// faces is shown, where the sign-in link leads, and what its form hands on.

import { describe, expect, it, vi } from "vitest";
import { AccountGateModel } from "../../models/accountGate";
import type { AccountGateState } from "../../models/accountGate";
import type { AccountOpening } from "../../platform/account/access";
import type { PlatformAdapter } from "../../platform/adapter";
import { allText, attrsOf, byId, renderRoot, required } from "../../testing";
import { AccountGate } from "./AccountGate";

const SIGN_IN_URL = "/login?next=%2Fweb%2Fsettings";
const LOCKED: AccountGateState = {
  kind: "LOCKED",
  accountId: "user-1",
  email: "owner@example.com",
  hasMasterPassword: true,
};

function gateIn(state: AccountGateState): {
  model: AccountGateModel;
  unlock: ReturnType<typeof vi.fn>;
} {
  const unlock = vi.fn((): Promise<AccountOpening> =>
    Promise.resolve({ isOpened: false, error: "Wrong master password." }),
  );
  const platform = {
    account: { access: { unlock } },
  } as unknown as PlatformAdapter;
  const model = new AccountGateModel(platform, () => undefined);
  model.state = state;
  return { model, unlock };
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

  it("asks an account that has a master password for it alone, and hands the form's password to the model", async () => {
    const { model, unlock } = gateIn(LOCKED);
    model.password = "hunter22";
    model.isRemembered = true;

    const page = renderRoot(AccountGate, { model });

    expect(allText(page)).toContain("owner@example.com");
    expect(
      attrsOf(required(byId(page, "account-gate-password"))),
    ).toMatchObject({ type: "password", autocomplete: "current-password" });
    expect(byId(page, "account-gate-confirm")).toBeUndefined();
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
    expect(unlock).toHaveBeenCalledWith("hunter22", true);
    expect(
      attrsOf(
        required(
          byId(renderRoot(AccountGate, { model }), "account-gate-error"),
        ),
      ).role,
    ).toBe("alert");
  });

  it("asks an account with no master password to set one, twice over", () => {
    const { model } = gateIn({ ...LOCKED, hasMasterPassword: false });

    const page = renderRoot(AccountGate, { model });

    expect(allText(page)).toContain("Set a master password");
    for (const id of ["account-gate-password", "account-gate-confirm"])
      expect(attrsOf(required(byId(page, id)))).toMatchObject({
        type: "password",
        autocomplete: "new-password",
      });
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
