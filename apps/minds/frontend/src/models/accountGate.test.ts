// The gate between the page and its account, over an adapter whose access
// and master password groups the test answers for.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  AccountAccess,
  AccountAccessGate,
} from "../platform/account/access";
import type {
  MasterPasswordRefusal,
  MasterPasswordResult,
} from "../platform/account/masterPassword";
import type { PlatformAdapter } from "../platform/adapter";
import { AccountGateModel, GATE_LOADING_DELAY_MS } from "./accountGate";

const LOCKED: AccountAccess = {
  kind: "LOCKED",
  accountId: "user-1",
  email: "owner@example.com",
};

const MASTER_PASSWORD_REMOVED: AccountAccess = {
  kind: "MASTER_PASSWORD_REMOVED",
  accountId: "user-1",
  email: "owner@example.com",
};

/** An account whose gate the test answers for: what stands in the way, how
 * an attempt to enter its master password ends, and that confirming its
 * master password's removal opens it. */
class FakeAccess implements AccountAccessGate {
  readonly calls: string[] = [];
  /** Why the next unlock is refused, or null when it opens the account. */
  refusal: MasterPasswordRefusal | null = null;

  constructor(public access: AccountAccess) {}

  read(): Promise<AccountAccess> {
    this.calls.push("read");
    return Promise.resolve(this.access);
  }

  unlock = (
    accountId: string,
    password: string,
    isRemembered: boolean,
  ): Promise<MasterPasswordResult<null>> => {
    this.calls.push(`unlock ${accountId} ${password} ${isRemembered}`);
    if (this.refusal !== null)
      return Promise.resolve({ ok: false, refusal: this.refusal });
    this.access = { kind: "OPEN", accountId: "user-1" };
    return Promise.resolve({ ok: true, value: null });
  };

  confirmRemoval = (accountId: string): Promise<MasterPasswordResult<null>> => {
    this.calls.push(`confirmRemoval ${accountId}`);
    this.access = { kind: "OPEN", accountId: "user-1" };
    return Promise.resolve({ ok: true, value: null });
  };
}

/** An account whose read is answered when the test answers it, and not
 * before. */
function slowAccess(): {
  access: FakeAccess;
  answer: (found: AccountAccess) => void;
} {
  const access = new FakeAccess(LOCKED);
  let answerRead: (found: AccountAccess) => void = () => undefined;
  access.read = () =>
    new Promise((resolve) => {
      answerRead = resolve;
    });
  return { access, answer: (found) => answerRead(found) };
}

function gateOver(access: FakeAccess): {
  gate: AccountGateModel;
  shown: number[];
  opened: Promise<string | null>;
} {
  const platform = {
    account: {
      access,
      masterPassword: {
        unlock: access.unlock,
        confirmRemoval: access.confirmRemoval,
      },
    },
  } as unknown as PlatformAdapter;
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

    gate.password = "the password";
    gate.isRemembered = true;
    await gate.submit();

    expect(access.calls).toEqual([
      "read",
      "unlock user-1 the password true",
      "read",
    ]);
    expect(await opened).toBe("user-1");
    expect(gate.password).toBe("");
  });

  it("says why a password did not open the account, and stays", async () => {
    const access = new FakeAccess(LOCKED);
    access.refusal = {
      kind: "WRONG_PASSWORD",
      message: "That is not the account's master password.",
    };
    const { gate } = gateOver(access);
    await Promise.resolve();
    await Promise.resolve();

    gate.password = "not it";
    await gate.submit();

    expect(gate.error).toBe("That is not the account's master password.");
    expect(gate.state.kind).toBe("LOCKED");
    expect(gate.isBusy).toBe(false);
    expect(gate.password).toBe("not it");
  });

  it("shows that the master password was removed elsewhere when an unlock finds none to enter", async () => {
    const access = new FakeAccess(LOCKED);
    access.refusal = {
      kind: "NOT_SET",
      message: "This account has no master password.",
    };
    const { gate } = gateOver(access);
    await Promise.resolve();
    await Promise.resolve();
    // The next read finds the account in the state the refusal named.
    access.access = MASTER_PASSWORD_REMOVED;

    gate.password = "the password before";
    await gate.submit();

    expect(gate.state).toEqual(MASTER_PASSWORD_REMOVED);
    expect(gate.error).toBe("");
    expect(gate.password).toBe("");
  });

  it("opens an account whose master password was removed elsewhere once that is confirmed", async () => {
    const access = new FakeAccess(MASTER_PASSWORD_REMOVED);
    const { gate, opened } = gateOver(access);
    await Promise.resolve();
    await Promise.resolve();

    await gate.confirmRemoval();

    expect(access.calls).toEqual(["read", "confirmRemoval user-1", "read"]);
    expect(await opened).toBe("user-1");
    expect(gate.isBusy).toBe(false);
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

describe("the account gate over an account that takes long to read", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("is drawn as asking once the read has gone unanswered for the delay, and not before", () => {
    const { gate, shown } = gateOver(slowAccess().access);

    vi.advanceTimersByTime(GATE_LOADING_DELAY_MS - 1);
    const shownBeforeTheDelay = [...shown];
    vi.advanceTimersByTime(1);

    expect(shownBeforeTheDelay).toEqual([]);
    expect(shown).toEqual([1]);
    expect(gate.state).toEqual({ kind: "LOADING" });
  });

  it.each([
    ["the delay passes before the answer", GATE_LOADING_DELAY_MS, 0],
    ["the answer comes before the delay has passed", 0, GATE_LOADING_DELAY_MS],
  ])(
    "is drawn once for an account something stands in the way of, when %s",
    async (_order, waitBeforeAnswer, waitAfterAnswer) => {
      const { access, answer } = slowAccess();
      const { gate, shown } = gateOver(access);

      await vi.advanceTimersByTimeAsync(waitBeforeAnswer);
      answer(LOCKED);
      await vi.advanceTimersByTimeAsync(waitAfterAnswer);

      expect(shown).toEqual([1]);
      expect(gate.state).toEqual(LOCKED);
    },
  );

  it("is never drawn for an account that opens before the delay has passed", async () => {
    const { access, answer } = slowAccess();
    const { shown, opened } = gateOver(access);
    vi.advanceTimersByTime(GATE_LOADING_DELAY_MS - 1);

    answer({ kind: "OPEN", accountId: "user-1" });
    const openAccountId = await opened;
    vi.advanceTimersByTime(GATE_LOADING_DELAY_MS);

    expect(openAccountId).toBe("user-1");
    expect(shown).toEqual([]);
  });
});
