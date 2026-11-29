// The gate between the page and its account, over an adapter whose access
// group the test answers for.

import { describe, expect, it, vi } from "vitest";
import type {
  AccountAccess,
  AccountAccessGate,
  AccountOpening,
} from "../platform/account/access";
import type { PlatformAdapter } from "../platform/adapter";
import { AccountGateModel } from "./accountGate";

const LOCKED: AccountAccess = {
  kind: "LOCKED",
  accountId: "user-1",
  email: "owner@example.com",
  hasMasterPassword: true,
};

class FakeAccess implements AccountAccessGate {
  readonly calls: string[] = [];
  opening: AccountOpening = { isOpened: true };

  constructor(public access: AccountAccess) {}

  read(): Promise<AccountAccess> {
    this.calls.push("read");
    return Promise.resolve(this.access);
  }

  unlock(password: string, isRemembered: boolean): Promise<AccountOpening> {
    this.calls.push(`unlock ${password} ${isRemembered}`);
    if (this.opening.isOpened)
      this.access = { kind: "OPEN", accountId: "user-1" };
    return Promise.resolve(this.opening);
  }

  setMasterPassword(
    password: string,
    isRemembered: boolean,
  ): Promise<AccountOpening> {
    this.calls.push(`set ${password} ${isRemembered}`);
    if (this.opening.isOpened)
      this.access = { kind: "OPEN", accountId: "user-1" };
    return Promise.resolve(this.opening);
  }
}

function gateOver(access: FakeAccess): {
  gate: AccountGateModel;
  shown: number[];
  opened: Promise<string | null>;
} {
  const platform = { account: { access } } as unknown as PlatformAdapter;
  const gate = new AccountGateModel(platform, () => undefined);
  const shown: number[] = [];
  const opened = gate.open(() => shown.push(1));
  return { gate, shown, opened };
}

describe("the account gate", () => {
  it("is never drawn on a platform whose pages are served with their accounts open", async () => {
    const { shown, opened, gate } = gateOver(
      new FakeAccess({ kind: "OPEN", accountId: null }),
    );

    expect(await opened).toBeNull();
    expect(shown).toEqual([]);
    expect(gate.state).toEqual({ kind: "LOADING" });
  });

  it("shows where to sign in, and does not open", async () => {
    const access = new FakeAccess({
      kind: "SIGNED_OUT",
      signInUrl: "/login?next=%2Fweb%2F",
    });
    const { gate, shown, opened } = gateOver(access);
    let isOpened = false;
    void opened.then(() => {
      isOpened = true;
    });
    await Promise.resolve();
    await Promise.resolve();

    expect(shown).toEqual([1]);
    expect(gate.state).toEqual(access.access);
    // Every promise that was ready has run by the next turn of the event loop.
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(isOpened).toBe(false);
  });

  it("opens a locked account with its master password, and hands on whose account it is", async () => {
    const access = new FakeAccess(LOCKED);
    const { gate, opened } = gateOver(access);
    await Promise.resolve();
    await Promise.resolve();
    expect(gate.isSettingPassword).toBe(false);

    gate.password = "the password";
    gate.isRemembered = true;
    await gate.submit();

    expect(access.calls).toEqual(["read", "unlock the password true", "read"]);
    expect(await opened).toBe("user-1");
    expect(gate.password).toBe("");
  });

  it("says why a password did not open the account, and stays", async () => {
    const access = new FakeAccess(LOCKED);
    access.opening = { isOpened: false, error: "Wrong master password." };
    const { gate } = gateOver(access);
    await Promise.resolve();
    await Promise.resolve();

    gate.password = "not it";
    await gate.submit();

    expect(gate.error).toBe("Wrong master password.");
    expect(gate.state.kind).toBe("LOCKED");
    expect(gate.isBusy).toBe(false);
    expect(gate.password).toBe("not it");
  });

  it("asks an account with no master password to set one, twice the same, before anything is sent", async () => {
    const access = new FakeAccess({ ...LOCKED, hasMasterPassword: false });
    const { gate, opened } = gateOver(access);
    await Promise.resolve();
    await Promise.resolve();
    expect(gate.isSettingPassword).toBe(true);

    gate.password = "a new password";
    gate.confirmPassword = "a new pasword";
    await gate.submit();
    expect(gate.error).toBe("The passwords do not match.");
    expect(access.calls).toEqual(["read"]);

    gate.confirmPassword = "a new password";
    await gate.submit();
    expect(access.calls).toEqual(["read", "set a new password false", "read"]);
    expect(await opened).toBe("user-1");
  });

  it("turns to the unlock form when another tab set the first password meanwhile", async () => {
    const access = new FakeAccess({ ...LOCKED, hasMasterPassword: false });
    access.opening = {
      isOpened: false,
      error: "A master password was just set from another tab or device.",
      isMasterPasswordSet: true,
    };
    const { gate } = gateOver(access);
    await Promise.resolve();
    await Promise.resolve();

    gate.password = "a new password";
    gate.confirmPassword = "a new password";
    await gate.submit();

    expect(gate.isSettingPassword).toBe(false);
    expect(gate.error).toContain("another tab");
    // The form that unlocks asks for the password the other tab set, not the one typed here.
    expect([gate.password, gate.confirmPassword]).toEqual(["", ""]);
  });

  it("says what went wrong, and can be tried again, when opening the account throws", async () => {
    const access = new FakeAccess(LOCKED);
    access.unlock = () => Promise.reject(new Error("out of memory"));
    const logged = vi
      .spyOn(console, "error")
      .mockImplementation(() => undefined);
    const { gate } = gateOver(access);
    await Promise.resolve();
    await Promise.resolve();

    gate.password = "hunter2 hunter2";
    await gate.submit();

    expect(gate.isBusy).toBe(false);
    expect(gate.error).toBe("out of memory");
    expect(gate.state).toEqual(LOCKED);
    expect(logged).toHaveBeenCalledOnce();
    logged.mockRestore();
  });

  it("says what went wrong when the account could not be read at all", async () => {
    const access = new FakeAccess(LOCKED);
    access.read = () => Promise.reject(new Error("storage is blocked"));
    const { gate, shown } = gateOver(access);
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();

    expect(gate.state).toEqual({
      kind: "UNREACHABLE",
      detail: "storage is blocked",
    });
    expect(shown).toEqual([1]);
  });

  it("says that it is asking while it asks again, and asks once however often it is asked to", async () => {
    const access = new FakeAccess({ kind: "UNREACHABLE", detail: "down" });
    const { gate } = gateOver(access);
    await Promise.resolve();
    await Promise.resolve();
    let answer: (access: AccountAccess) => void = () => undefined;
    access.read = () => {
      access.calls.push("read");
      return new Promise((resolve) => {
        answer = resolve;
      });
    };

    const asked = gate.read();
    void gate.read();

    expect(gate.state).toEqual({ kind: "LOADING" });
    expect(access.calls).toEqual(["read", "read"]);

    answer(LOCKED);
    await asked;
    expect(gate.state).toEqual(LOCKED);
    // The answer is in, so the gate can be asked once more.
    void gate.read();
    expect(access.calls).toEqual(["read", "read", "read"]);
  });

  it("asks again when the account could not be reached", async () => {
    const access = new FakeAccess({ kind: "UNREACHABLE", detail: "down" });
    const { gate, opened } = gateOver(access);
    await Promise.resolve();
    await Promise.resolve();
    expect(gate.state).toEqual({ kind: "UNREACHABLE", detail: "down" });

    access.access = { kind: "OPEN", accountId: "user-1" };
    await gate.read();

    expect(await opened).toBe("user-1");
  });
});
