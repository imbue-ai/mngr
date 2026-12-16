// The account's choice on reporting its errors as a page holds it, and the
// question that asks for it once a failure of the page waits on the answer.

import type m from "mithril";
import { describe, expect, it } from "vitest";
import { FakeReportingChoice } from "../platform/account/reportingChoice.testing";
import {
  attrsOf,
  byId,
  collectText,
  collectVnodes,
  platformOverJson,
  renderRoot,
  settle,
  withReportingChoice,
} from "../testing";
import { Button } from "../views/components/Button";
import { DialogCloseButton, Modal } from "../views/components/Modal";
import { ReportingQuestionModal } from "../views/components/ReportingQuestionModal";
import {
  REPORTING_CONSENT_QUESTION,
  REPORTING_MORE_DETAIL,
} from "./onboarding";
import { ReportingChoiceModel } from "./reportingChoice";

const ACCOUNT = "user-7";

function unanswered() {
  return Promise.resolve({ ok: false as const, status: 0, body: null });
}

/** A model over a platform whose account has stored `stored`. */
function modelOver(stored: boolean | null) {
  const choice = new FakeReportingChoice(stored);
  let redrawCount = 0;
  const model = new ReportingChoiceModel(
    withReportingChoice(platformOverJson(unanswered), choice),
    () => {
      redrawCount += 1;
    },
  );
  return { choice, model, redrawCount: () => redrawCount };
}

/** A model whose page has a failure waiting on the answer of an account
 * that never gave one. */
function modelAsking() {
  const world = modelOver(null);
  world.choice.ask(ACCOUNT);
  return world;
}

function press(tree: unknown, id: string): void {
  const button = byId(tree, id);
  if (button === undefined) throw new Error(`no ${id} to press`);
  (attrsOf(button).onclick as () => void)();
}

function drawn(model: ReportingChoiceModel): m.Children {
  return renderRoot(ReportingQuestionModal, { model }) as unknown as m.Children;
}

const ANSWER_BUTTON_IDS = [
  "reporting-question-decline",
  "reporting-question-accept",
];

/** The id of each button the dialog's own view draws. */
function buttonIds(tree: unknown): unknown[] {
  return collectVnodes(tree)
    .filter((vnode) => vnode.tag === Button)
    .map((vnode) => attrsOf(vnode).id);
}

describe("ReportingChoiceModel", () => {
  it("asks nothing of an account, and reads nothing, until a failure of its page waits on its answer", () => {
    const { model, choice, redrawCount } = modelOver(null);
    expect(model.isQuestionDue).toBe(false);
    expect(choice.calls).toEqual([]);
    const drawnBefore = redrawCount();

    choice.ask(ACCOUNT);

    expect(model.answer).toBeNull();
    expect(model.isQuestionDue).toBe(true);
    expect(redrawCount()).toBeGreaterThan(drawnBefore);
  });

  it("stops asking once the window asks nobody any longer", () => {
    const { model, choice } = modelAsking();

    // The window learned the answer the account gave in another browser.
    choice.ask(null);

    expect(model.isQuestionDue).toBe(false);
  });

  it("stores either answer, after which nothing is asked", async () => {
    for (const isAllowed of [true, false]) {
      const { model, choice } = modelAsking();

      await model.choose(isAllowed);

      expect(choice.stored).toBe(isAllowed);
      expect(choice.calls).toContain(`write ${ACCOUNT} ${String(isAllowed)}`);
      expect(model.answer).toBe(isAllowed);
      expect(model.isQuestionDue).toBe(false);
      expect(model.failure).toBeNull();
    }
  });

  it("is busy while an answer is being stored, and takes no second one meanwhile", async () => {
    const { model, choice } = modelAsking();
    const release = choice.hold();

    const chosen = model.choose(true);
    expect(model.isBusy).toBe(true);
    void model.choose(false);
    release();
    await chosen;
    await settle();

    expect(model.isBusy).toBe(false);
    expect(choice.calls.filter((call) => call.startsWith("write"))).toEqual([
      `write ${ACCOUNT} true`,
    ]);
  });

  it("says so when an answer was not stored, and keeps asking until one is", async () => {
    const { model, choice } = modelAsking();
    choice.isNextWriteRefused = true;

    await model.choose(true);

    expect(model.failure).not.toBeNull();
    expect(model.answer).toBeNull();
    // Nothing was stored, so the account is still one that never answered.
    expect(choice.stored).toBeNull();
    expect(model.isQuestionDue).toBe(true);

    await model.choose(true);

    expect(model.failure).toBeNull();
    expect(model.isQuestionDue).toBe(false);
  });

  it("takes what another tab learned of this account's answer, and nothing of another account's", () => {
    const { model, choice, redrawCount } = modelAsking();
    const drawnBefore = redrawCount();

    choice.learnElsewhere("someone-else", true);
    expect(model.answer).toBeNull();
    expect(model.isQuestionDue).toBe(true);

    choice.learnElsewhere(ACCOUNT, false);
    expect(model.answer).toBe(false);
    expect(model.isQuestionDue).toBe(false);
    expect(redrawCount()).toBeGreaterThan(drawnBefore);
  });

  it("reads the stored answer when asked to, for a page that shows it, and asks nothing on the strength of it", async () => {
    const { model, choice } = modelOver(null);

    await model.read(ACCOUNT);
    expect(model.answer).toBeNull();
    expect(model.isQuestionDue).toBe(false);

    choice.stored = true;
    await model.read();
    expect(model.answer).toBe(true);
  });

  it("says why the stored answer could not be read, and reads again when asked to", async () => {
    const { model, choice } = modelOver(false);
    choice.isNextReadRefused = true;

    await model.read(ACCOUNT);
    expect(model.answer).toBeUndefined();
    expect(model.readFailure).not.toBeNull();

    await model.read();
    expect(model.answer).toBe(false);
    expect(model.readFailure).toBeNull();
  });

  it("holds no choice on a platform where the choice is not the account's", async () => {
    const model = new ReportingChoiceModel(
      platformOverJson(unanswered),
      () => undefined,
    );

    await model.read(ACCOUNT);
    await model.choose(true);

    expect(model.isOffered).toBe(false);
    expect(model.answer).toBeUndefined();
    expect(model.isQuestionDue).toBe(false);
  });
});

describe("ReportingQuestionModal", () => {
  it("asks in the desktop's words, with neither answer chosen in advance and no way to put it away", async () => {
    const { model } = modelAsking();

    const tree = drawn(model);

    const text = collectText(tree).join(" ");
    expect(text).toContain("Help improve Imbue Studio");
    expect(text).toContain(REPORTING_CONSENT_QUESTION);
    expect(text).toContain(REPORTING_MORE_DETAIL);
    const decline = attrsOf(byId(tree, "reporting-question-decline") ?? {});
    const accept = attrsOf(byId(tree, "reporting-question-accept") ?? {});
    // Neither button is drawn as the one to press.
    expect(decline.variant).toBe("secondary");
    expect(accept.variant).toBe("secondary");
    expect(decline.autofocus).toBeUndefined();
    expect(accept.autofocus).toBeUndefined();
    const vnodes = collectVnodes(tree);
    expect(vnodes.some((vnode) => vnode.tag === DialogCloseButton)).toBe(false);
    const modal = vnodes.find((vnode) => vnode.tag === Modal);
    expect(attrsOf(modal ?? {}).onClose).toBeUndefined();
    expect(attrsOf(modal ?? {}).isBackdropDismissable).toBe(false);
    expect(buttonIds(tree)).toEqual(ANSWER_BUTTON_IDS);
  });

  it("stores the answer of the button that was pressed", async () => {
    const yes = modelAsking();
    press(drawn(yes.model), "reporting-question-accept");
    await settle();
    expect(yes.choice.stored).toBe(true);

    const no = modelAsking();
    press(drawn(no.model), "reporting-question-decline");
    await settle();
    expect(no.choice.stored).toBe(false);
  });

  it("holds both buttons while an answer is being stored", async () => {
    const { model, choice } = modelAsking();
    const release = choice.hold();
    void model.choose(true);

    const tree = drawn(model);

    expect(
      attrsOf(byId(tree, "reporting-question-accept") ?? {}).disabled,
    ).toBe(true);
    expect(
      attrsOf(byId(tree, "reporting-question-decline") ?? {}).disabled,
    ).toBe(true);
    release();
    await settle();
  });

  it("says that an answer was not stored, and goes on asking, with no way to put it away", async () => {
    const { model, choice } = modelAsking();
    choice.isNextWriteRefused = true;
    await model.choose(false);

    const tree = drawn(model);

    expect(byId(tree, "reporting-question-error")).toBeDefined();
    expect(buttonIds(tree)).toEqual(ANSWER_BUTTON_IDS);
  });
});
