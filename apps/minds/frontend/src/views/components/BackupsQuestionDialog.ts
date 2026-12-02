// The question the backups of a workspace raise, as a dialog over the page
// that turns them on: whether to set a master password before a workspace
// that is not on Imbue Cloud gets backups under an account that has none
// (specs/master-password/spec.md, section 5.11). The create form and the
// template create page ask it of a create, and the Backup page of backups
// that are turned on later. Its two answers each go on with what was asked
// for, and putting it away does nothing.

import m from "mithril";
import type { BackupsQuestionModel } from "../../models/masterPassword";
import {
  BACKUPS_QUESTION_HEADING,
  BACKUPS_QUESTION_SENTENCE,
  NOT_NOW_LABEL,
  SET_MASTER_PASSWORD_LABEL,
} from "../../models/masterPassword";
import { Button, ButtonSubmit } from "./Button";
import { FormLabel, TextInput } from "./FormControls";
import { DialogCloseButton, Modal } from "./Modal";
import { Spinner } from "./Spinner";
import { InlineError } from "./errorDesign";

export interface BackupsQuestionDialogAttrs {
  model: BackupsQuestionModel;
}

export function BackupsQuestionDialog(): m.Component<BackupsQuestionDialogAttrs> {
  return {
    view(vnode) {
      const { model } = vnode.attrs;
      const cancel = (): void => model.cancel();
      return m(
        Modal,
        {
          id: "backups-question-dialog",
          isOpen: model.isAsking,
          size: "md",
          cardExtra: "relative",
          // An answer is on its way, or the dialog holds a typed password: a stray click does not put it away.
          isBackdropDismissable: false,
          onClose: cancel,
        },
        [
          m(DialogCloseButton, { onClose: cancel }),
          m(
            "form",
            {
              id: "backups-question-form",
              class: "flex flex-col gap-3",
              onsubmit: (event: Event) => {
                event.preventDefault();
                void model.setPassword();
              },
            },
            [
              m("h2", { class: "type-heading pr-8" }, BACKUPS_QUESTION_HEADING),
              m(
                "p",
                {
                  id: "backups-question-sentence",
                  class: "type-body text-secondary",
                },
                BACKUPS_QUESTION_SENTENCE,
              ),
              m("div", [
                m(
                  FormLabel,
                  { target: "backups-question-password" },
                  "Master password",
                ),
                m(TextInput, {
                  id: "backups-question-password",
                  name: "password",
                  type: "password",
                  autocomplete: "new-password",
                  required: true,
                  disabled: model.isBusy,
                  value: model.draft.password,
                  oninput: (event: InputEvent) => {
                    model.draft.password = (
                      event.target as HTMLInputElement
                    ).value;
                  },
                }),
              ]),
              m("div", [
                m(
                  FormLabel,
                  { target: "backups-question-confirm" },
                  "Type it again",
                ),
                m(TextInput, {
                  id: "backups-question-confirm",
                  name: "confirmation",
                  type: "password",
                  autocomplete: "new-password",
                  required: true,
                  disabled: model.isBusy,
                  value: model.draft.confirmation,
                  oninput: (event: InputEvent) => {
                    model.draft.confirmation = (
                      event.target as HTMLInputElement
                    ).value;
                  },
                }),
              ]),
              model.error
                ? m(
                    "div",
                    { id: "backups-question-error", role: "alert" },
                    m(InlineError, { message: model.error }),
                  )
                : null,
              m("div", { class: "flex items-center justify-end gap-2" }, [
                m(
                  Button,
                  {
                    id: "backups-question-decline",
                    variant: "secondary",
                    disabled: model.isBusy,
                    onclick: () => void model.decline(),
                  },
                  NOT_NOW_LABEL,
                ),
                m(
                  ButtonSubmit,
                  { id: "backups-question-set", disabled: model.isBusy },
                  model.isBusy
                    ? [m(Spinner, { size: "sm" }), "Working…"]
                    : SET_MASTER_PASSWORD_LABEL,
                ),
              ]),
            ],
          ),
        ],
      );
    },
  };
}
