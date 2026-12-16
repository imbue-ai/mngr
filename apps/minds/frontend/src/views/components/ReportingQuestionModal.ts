// The question an account that never answered is asked once: whether the
// page may report its errors. What an answer records is the model's
// (models/reportingChoice.ts); this only asks and takes the answer.
//
// Neither answer is chosen in advance: the two buttons are drawn alike, and
// the dialog has no way out that would leave the account unanswered.

import m from "mithril";
import {
  REPORTING_CONSENT_QUESTION,
  REPORTING_MORE_DETAIL,
} from "../../models/onboarding";
import type { ReportingChoiceModel } from "../../models/reportingChoice";
import { Button } from "./Button";
import { Link } from "./Link";
import { Modal } from "./Modal";
import { settingsFailureLine } from "./SettingsFailureLine";

export interface ReportingQuestionModalAttrs {
  model: ReportingChoiceModel;
}

export function ReportingQuestionModal(): m.Component<ReportingQuestionModalAttrs> {
  return {
    view(vnode) {
      const { model } = vnode.attrs;
      return m(
        Modal,
        { isOpen: true, isBackdropDismissable: false, size: "lg" },
        [
          m("div", { class: "flex flex-col gap-4", id: "reporting-question" }, [
            m(
              "h2",
              { class: "type-heading text-primary" },
              "Help improve Imbue Studio",
            ),
            m(
              "p",
              { class: "type-body text-secondary" },
              REPORTING_CONSENT_QUESTION,
            ),
            m(
              "p",
              { class: "type-helper text-tertiary" },
              REPORTING_MORE_DETAIL,
            ),
            m("p", { class: "type-helper text-tertiary" }, [
              "Our privacy policy is ",
              m(
                Link,
                {
                  href: "https://imbue.com/privacy/",
                  target: "_blank",
                  rel: "noopener",
                },
                "here",
              ),
              ".",
            ]),
            settingsFailureLine("reporting-question-error", model.failure),
            m("div", { class: "flex flex-wrap items-center gap-2 pt-1" }, [
              m(
                Button,
                {
                  variant: "secondary",
                  id: "reporting-question-decline",
                  disabled: model.isBusy,
                  onclick: () => void model.choose(false),
                },
                "No thanks",
              ),
              m(
                Button,
                {
                  variant: "secondary",
                  id: "reporting-question-accept",
                  disabled: model.isBusy,
                  onclick: () => void model.choose(true),
                },
                "Yes, send reports",
              ),
            ]),
          ]),
        ],
      );
    },
  };
}
