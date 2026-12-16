// The question one tab holds for an account that never answered: who is
// being asked, who waits on the answer, and what ends the wait.

import { describe, expect, it } from "vitest";
import { createReportingQuestion } from "./question";

const ACCOUNT = "user-7";

/** A question over a record and a session the test moves by hand. */
function questionOver() {
  const world = {
    signedIn: ACCOUNT,
    /** What the browser learned within the minute, by account. */
    learned: new Map<string, boolean | null>(),
    refused: new Set<string>(),
    learnElsewhere: (_accountId: string, _answer: boolean | null): void =>
      undefined,
    sessionChanged: (): void => undefined,
  };
  const question = createReportingQuestion({
    record: {
      fresh: (accountId) => {
        const answer = world.learned.get(accountId);
        return answer === undefined ? null : { answer };
      },
      isRefused: (accountId) => world.refused.has(accountId),
      onLearnedElsewhere: (listener) => {
        world.learnElsewhere = listener;
        return () => undefined;
      },
    },
    session: {
      accountId: () => world.signedIn,
      onChanged: (listener) => {
        world.sessionChanged = listener;
        return () => undefined;
      },
    },
  });
  const asked: (string | null)[] = [];
  const stopListening = question.onAsked((accountId) => asked.push(accountId));
  return { world, question, asked, stopListening };
}

describe("createReportingQuestion", () => {
  it("asks an account once, however many wait on its answer, and tells each once it has answered", async () => {
    const { question, asked } = questionOver();
    expect(asked).toEqual([null]);

    const first = question.ask(ACCOUNT);
    const second = question.ask(ACCOUNT);
    expect(asked).toEqual([null, ACCOUNT]);

    question.answered(ACCOUNT);

    expect(await first).toBe(true);
    expect(await second).toBe(true);
    expect(asked).toEqual([null, ACCOUNT, null]);
  });

  it("tells a listener that comes later who is being asked, and nothing once it was taken off", async () => {
    const { question, stopListening, asked } = questionOver();
    const waiting = question.ask(ACCOUNT);
    const late: (string | null)[] = [];

    question.onAsked((accountId) => late.push(accountId));
    stopListening();
    question.answered(ACCOUNT);
    await waiting;

    expect(late).toEqual([ACCOUNT, null]);
    expect(asked).toEqual([null, ACCOUNT]);
  });

  it("takes an answer another tab of the browser learned, and nothing of one never given or of another account", async () => {
    const { world, question, asked } = questionOver();
    const waiting = question.ask(ACCOUNT);

    world.learnElsewhere(ACCOUNT, null);
    world.learnElsewhere("someone-else", true);
    question.answered("someone-else");
    expect(asked).toEqual([null, ACCOUNT]);

    world.learnElsewhere(ACCOUNT, false);
    expect(await waiting).toBe(true);
  });

  it("tells whoever waits that nobody is left to answer, once the browser is signed in to another account or to none", async () => {
    for (const next of ["", "someone-else"]) {
      const { world, question, asked } = questionOver();
      const waiting = question.ask(ACCOUNT);
      // The account's name moved: it is still the one signed in.
      world.sessionChanged();
      expect(asked).toEqual([null, ACCOUNT]);

      world.signedIn = next;
      world.sessionChanged();

      expect(await waiting).toBe(false);
      expect(asked).toEqual([null, ACCOUNT, null]);
    }
  });

  it("asks nobody who has answered since, in this browser or the connector's store", async () => {
    const stored = questionOver();
    stored.world.learned.set(ACCOUNT, false);
    expect(await stored.question.ask(ACCOUNT)).toBe(true);
    expect(stored.asked).toEqual([null]);

    const refused = questionOver();
    refused.world.refused.add(ACCOUNT);
    expect(await refused.question.ask(ACCOUNT)).toBe(true);
    expect(refused.asked).toEqual([null]);
  });

  it("asks an account the browser learned has never answered, and none it is not signed in to", async () => {
    const { world, question, asked } = questionOver();
    world.learned.set(ACCOUNT, null);

    expect(await question.ask("someone-else")).toBe(false);
    expect(asked).toEqual([null]);

    void question.ask(ACCOUNT);
    expect(asked).toEqual([null, ACCOUNT]);
  });
});
