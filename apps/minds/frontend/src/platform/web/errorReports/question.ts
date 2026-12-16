// The question one tab holds for an account that never answered whether its
// errors may be reported: the account is asked once a failure of its page
// waits on the answer, and not before
// (specs/web-desktop-consolidation/phase_5_web_error_reporting.md, sections
// 7.1 and 8.5). The tab holds it in memory alone, so a page that is loaded
// again asks nothing until it has a failure of its own.

import type { WebSession } from "../account/session";
import type { ChoiceRecord } from "./choiceRecord";

export interface ReportingQuestionDeps {
  readonly record: Pick<
    ChoiceRecord,
    "fresh" | "isRefused" | "onLearnedElsewhere"
  >;
  readonly session: Pick<WebSession, "accountId" | "onChanged">;
}

export interface ReportingQuestion {
  /** Ask `accountId`, and settle once the tab knows what became of the
   * question: true once the account has answered, and false once the browser
   * is no longer signed in to it. An account that is being asked is not
   * asked a second time, and one that has answered since is not asked. */
  ask(accountId: string): Promise<boolean>;
  /** The tab learned that `accountId` has answered. */
  answered(accountId: string): void;
  /** Call `listener` with the account that is being asked, or null when none
   * is: now, and each time that changes. Answers a function that takes the
   * listener off. */
  onAsked(listener: (accountId: string | null) => void): () => void;
}

interface Asked {
  readonly accountId: string;
  readonly waiting: ((wasAnswered: boolean) => void)[];
}

export function createReportingQuestion(
  deps: ReportingQuestionDeps,
): ReportingQuestion {
  const { record, session } = deps;
  const listeners = new Set<(accountId: string | null) => void>();
  let asked: Asked | null = null;

  function end(wasAnswered: boolean): void {
    if (asked === null) return;
    const { waiting } = asked;
    asked = null;
    for (const listener of [...listeners]) listener(null);
    for (const settle of waiting) settle(wasAnswered);
  }

  function answered(accountId: string): void {
    if (asked?.accountId === accountId) end(true);
  }

  record.onLearnedElsewhere((accountId, answer) => {
    if (answer !== null) answered(accountId);
  });
  session.onChanged(() => {
    if (asked !== null && session.accountId() !== asked.accountId) end(false);
  });

  return {
    ask(accountId) {
      // What the browser learned since the failure was raised is the later
      // word.
      const learned = record.fresh(accountId);
      if (
        (learned !== null && learned.answer !== null) ||
        record.isRefused(accountId)
      )
        return Promise.resolve(true);
      if (session.accountId() !== accountId) return Promise.resolve(false);
      if (asked?.accountId !== accountId) {
        end(false);
        asked = { accountId, waiting: [] };
        for (const listener of [...listeners]) listener(accountId);
      }
      const { waiting } = asked;
      return new Promise((resolve) => waiting.push(resolve));
    },

    answered,

    onAsked(listener) {
      listeners.add(listener);
      listener(asked?.accountId ?? null);
      return () => {
        listeners.delete(listener);
      };
    },
  };
}
