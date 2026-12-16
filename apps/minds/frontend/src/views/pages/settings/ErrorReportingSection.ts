// Settings' section for the account's own choice on whether the page reports
// its errors, on a platform where that choice is the account's. The app's
// own setting of the same name, on a platform that keeps one, is a section
// of the Studio tab.

import m from "mithril";
import type { ReportingChoiceModel } from "../../../models/reportingChoice";
import { SectionHeader } from "../../components/Layout";
import { settingsFailureLine } from "../../components/SettingsFailureLine";

export interface ErrorReportingSectionAttrs {
  model: ReportingChoiceModel;
  /** The account the page is for, whose choice this is. */
  accountId: string;
}

export function ErrorReportingSection(): m.Component<ErrorReportingSectionAttrs> {
  return {
    // The account may have answered in another browser since the page read
    // its answer.
    oninit(vnode) {
      void vnode.attrs.model.read(vnode.attrs.accountId);
    },
    view(vnode) {
      const { model } = vnode.attrs;
      if (!model.isOffered) return null;
      const isRead = model.answer !== undefined;
      return m("section", { id: "settings-error-reporting", class: "mt-8" }, [
        m(SectionHeader, "Error reporting"),
        m(
          "p",
          {
            id: "web-error-reporting-scope",
            class: "type-helper text-tertiary mb-3",
          },
          "Applies to this account on the web, in every browser you sign in to. The desktop app keeps its own setting.",
        ),
        m(
          "label",
          { class: "flex items-start justify-between gap-3 cursor-pointer" },
          [
            m("span", [
              m(
                "span",
                { class: "type-body text-primary font-semibold" },
                "Report unexpected errors",
              ),
              m(
                "span",
                { class: "block type-helper text-tertiary" },
                "Automatically send a report to Imbue when something goes wrong on this page, so we can find and " +
                  "fix problems quickly.",
              ),
            ]),
            m("input", {
              type: "checkbox",
              id: "web-report-errors-toggle",
              class: "mt-1 shrink-0",
              checked: model.answer === true,
              disabled: !isRead || model.isBusy,
              onchange: (event: Event) => {
                void model.choose((event.target as HTMLInputElement).checked);
              },
            }),
          ],
        ),
        settingsFailureLine(
          "web-error-reporting-error",
          model.failure ?? (isRead ? null : model.readFailure),
        ),
        m(
          "p",
          { class: "type-helper text-tertiary mt-3" },
          "A report says what went wrong, where in Studio's code, and which browser you use. It carries a random " +
            "id this browser keeps, and never your account's id or your email address, though the text of an error " +
            "can name something.",
        ),
      ]);
    },
  };
}
