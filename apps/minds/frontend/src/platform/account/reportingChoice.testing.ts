// An account's own choice on reporting its errors, as a platform that has
// one answers it, for a test of what a page does with it.

import type { ClientResult } from "../result";
import type { AccountReportingChoice } from "./reportingChoice";

const REFUSED: ClientResult<never> = {
  ok: false,
  status: 502,
  body: { detail: "Bad gateway" },
  answeredBy: "upstream",
};

export class FakeReportingChoice implements AccountReportingChoice {
  /** What the account has stored: null while it never answered. */
  stored: boolean | null;
  /** Whether the next read, and the next write, is refused. */
  isNextReadRefused = false;
  isNextWriteRefused = false;
  /** Every call, as "read <account>" or "write <account> <answer>". */
  readonly calls: string[] = [];
  private readonly listeners = new Set<
    (accountId: string, answer: boolean | null) => void
  >();
  private readonly askedListeners = new Set<
    (accountId: string | null) => void
  >();
  private asked: string | null = null;
  private held: Promise<void> | null = null;

  constructor(stored: boolean | null = null) {
    this.stored = stored;
  }

  /** Hold back the answer to every call until the function this answers is
   * called. */
  hold(): () => void {
    let release: () => void = () => undefined;
    this.held = new Promise((resolve) => {
      release = resolve;
    });
    return () => {
      this.held = null;
      release();
    };
  }

  /** Another window of the client learned the account's answer. */
  learnElsewhere(accountId: string, answer: boolean | null): void {
    this.stored = answer;
    for (const listener of [...this.listeners]) listener(accountId, answer);
    if (answer !== null && accountId === this.asked) this.ask(null);
  }

  /** A failure of the window's page waits on `accountId`'s answer, so the
   * window asks for it; or, with null, the window asks nobody any longer. */
  ask(accountId: string | null): void {
    this.asked = accountId;
    for (const listener of [...this.askedListeners]) listener(accountId);
  }

  get listenerCount(): number {
    return this.listeners.size;
  }

  async read(accountId: string): Promise<ClientResult<boolean | null>> {
    this.calls.push(`read ${accountId}`);
    await this.held;
    if (this.isNextReadRefused) {
      this.isNextReadRefused = false;
      return REFUSED;
    }
    return { ok: true, status: 200, body: this.stored };
  }

  async write(
    accountId: string,
    isAllowed: boolean,
  ): Promise<ClientResult<boolean | null>> {
    this.calls.push(`write ${accountId} ${String(isAllowed)}`);
    await this.held;
    if (this.isNextWriteRefused) {
      this.isNextWriteRefused = false;
      return REFUSED;
    }
    this.stored = isAllowed;
    if (accountId === this.asked) this.ask(null);
    return { ok: true, status: 200, body: isAllowed };
  }

  onLearnedElsewhere(
    listener: (accountId: string, answer: boolean | null) => void,
  ): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  onAsked(listener: (accountId: string | null) => void): () => void {
    this.askedListeners.add(listener);
    listener(this.asked);
    return () => {
      this.askedListeners.delete(listener);
    };
  }
}
