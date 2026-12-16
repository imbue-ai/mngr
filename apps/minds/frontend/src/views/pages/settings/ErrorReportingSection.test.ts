// Settings' section for the account's own choice on reporting its errors.

import type m from "mithril";
import { describe, expect, it } from "vitest";
import { ReportingChoiceModel } from "../../../models/reportingChoice";
import { FakeReportingChoice } from "../../../platform/account/reportingChoice.testing";
import {
  attrsOf,
  byId,
  collectText,
  platformOverJson,
  renderRoot,
  settle,
  withReportingChoice,
} from "../../../testing";
import { ErrorReportingSection } from "./ErrorReportingSection";

const ACCOUNT = "user-7";

function unanswered() {
  return Promise.resolve({ ok: false as const, status: 0, body: null });
}

function sectionOver(stored: boolean | null) {
  const choice = new FakeReportingChoice(stored);
  const model = new ReportingChoiceModel(
    withReportingChoice(platformOverJson(unanswered), choice),
    () => undefined,
  );
  const draw = (): m.Children =>
    renderRoot(ErrorReportingSection, {
      model,
      accountId: ACCOUNT,
    }) as unknown as m.Children;
  return { choice, model, draw };
}

function toggleOf(tree: unknown): Record<string, unknown> {
  const toggle = byId(tree, "web-report-errors-toggle");
  if (toggle === undefined) throw new Error("no switch is drawn");
  return attrsOf(toggle);
}

function flip(tree: unknown, isChecked: boolean): void {
  (toggleOf(tree).onchange as (event: unknown) => void)({
    target: { checked: isChecked },
  });
}

describe("ErrorReportingSection", () => {
  it("draws its switch on for an account that said yes, and off for one that said no or never answered", async () => {
    for (const [stored, isOn] of [
      [true, true],
      [false, false],
      [null, false],
    ] as const) {
      const { model, draw } = sectionOver(stored);
      await model.read(ACCOUNT);

      expect(toggleOf(draw()).checked).toBe(isOn);
      expect(toggleOf(draw()).disabled).toBe(false);
    }
  });

  it("says whom the choice is for", async () => {
    const { model, draw } = sectionOver(true);
    await model.read(ACCOUNT);

    const text = collectText(draw()).join(" ");

    expect(text).toContain("Error reporting");
    expect(text).toContain(
      "Applies to this account on the web, in every browser you sign in to. The desktop app keeps its own setting.",
    );
  });

  it("stores the answer the switch is flipped to, which answers the question too", async () => {
    const { model, choice, draw } = sectionOver(null);
    await model.read(ACCOUNT);

    flip(draw(), true);
    await settle();

    expect(choice.stored).toBe(true);
    expect(toggleOf(draw()).checked).toBe(true);
    expect(model.isQuestionDue).toBe(false);

    flip(draw(), false);
    await settle();
    expect(choice.stored).toBe(false);
  });

  it("leaves the switch where it was, with the reason, when a change was not stored", async () => {
    const { model, choice, draw } = sectionOver(true);
    await model.read(ACCOUNT);
    choice.isNextWriteRefused = true;

    flip(draw(), false);
    await settle();

    expect(toggleOf(draw()).checked).toBe(true);
    expect(byId(draw(), "web-error-reporting-error")).toBeDefined();
  });

  it("holds its switch until the stored answer has been read, and says so when it could not be", async () => {
    const { model, choice, draw } = sectionOver(true);
    expect(toggleOf(draw()).disabled).toBe(true);

    choice.isNextReadRefused = true;
    await model.read(ACCOUNT);

    expect(toggleOf(draw()).disabled).toBe(true);
    expect(byId(draw(), "web-error-reporting-error")).toBeDefined();
  });

  it("reads the stored answer again each time it is opened", async () => {
    const { model, choice } = sectionOver(false);
    await model.read(ACCOUNT);
    // The account says yes in another browser.
    choice.stored = true;

    const instance = ErrorReportingSection();
    instance.oninit?.call(instance, {
      attrs: { model, accountId: ACCOUNT },
    } as never);
    await settle();

    expect(model.answer).toBe(true);
  });

  it("draws nothing on a platform where the choice is not the account's", () => {
    const model = new ReportingChoiceModel(
      platformOverJson(unanswered),
      () => undefined,
    );

    expect(
      renderRoot(ErrorReportingSection, { model, accountId: ACCOUNT }),
    ).toBeNull();
  });
});
