// The master password an account needs before it can own a cloud connection on
// this computer (specs/account-settings-and-providers, 4.5), as a dialog over
// Settings: a new one for an account that has none, or the one it has for an
// account that has not entered it here. Whatever asked for a connection dialog
// gets it once this one is done, and putting it away opens nothing.

import m from "mithril";
import type { ConnectionPasswordModel } from "../../../models/masterPassword";
import {
  CONNECTION_PASSWORD_ENTER_HEADING,
  CONNECTION_PASSWORD_ENTER_SENTENCE,
  CONNECTION_PASSWORD_SET_HEADING,
  CONNECTION_PASSWORD_SET_SENTENCE,
  SET_MASTER_PASSWORD_LABEL,
} from "../../../models/masterPassword";
import { Button, ButtonSubmit } from "../../components/Button";
import { FormLabel, TextInput } from "../../components/FormControls";
import { DialogCloseButton, Modal } from "../../components/Modal";
import { Spinner } from "../../components/Spinner";
import { InlineError } from "../../components/errorDesign";

export interface ConnectionPasswordDialogAttrs {
  model: ConnectionPasswordModel;
}

function passwordField(
  id: string,
  name: string,
  label: string,
  autocomplete: string,
  value: string,
  isDisabled: boolean,
  onInput: (value: string) => void,
): m.Children {
  return m("div", [
    m(FormLabel, { target: id }, label),
    m(TextInput, {
      id,
      name,
      type: "password",
      autocomplete,
      required: true,
      disabled: isDisabled,
      value,
      oninput: (event: InputEvent) => onInput((event.target as HTMLInputElement).value),
    }),
  ]);
}

export function ConnectionPasswordDialog(): m.Component<ConnectionPasswordDialogAttrs> {
  return {
    view(vnode) {
      const { model } = vnode.attrs;
      const isSetting = model.need === "SET_MASTER_PASSWORD";
      const cancel = (): void => model.cancel();
      return m(
        Modal,
        {
          id: "connection-password-dialog",
          isOpen: model.isAsking,
          size: "md",
          cardExtra: "relative",
          // The dialog holds a typed password: a stray click does not put it away.
          isBackdropDismissable: false,
          onClose: cancel,
        },
        [
          m(DialogCloseButton, { onClose: cancel }),
          m(
            "form",
            {
              id: "connection-password-form",
              class: "flex flex-col gap-3",
              "data-connection-password-need": model.need,
              onsubmit: (event: Event) => {
                event.preventDefault();
                void model.submit();
              },
            },
            [
              m(
                "h2",
                { class: "type-heading pr-8" },
                isSetting ? CONNECTION_PASSWORD_SET_HEADING : CONNECTION_PASSWORD_ENTER_HEADING,
              ),
              m(
                "p",
                { id: "connection-password-sentence", class: "type-body text-secondary" },
                isSetting ? CONNECTION_PASSWORD_SET_SENTENCE : CONNECTION_PASSWORD_ENTER_SENTENCE,
              ),
              isSetting
                ? [
                    passwordField(
                      "connection-password-new",
                      "password",
                      "Master password",
                      "new-password",
                      model.draft.password,
                      model.isBusy,
                      (value) => {
                        model.draft.password = value;
                      },
                    ),
                    passwordField(
                      "connection-password-confirm",
                      "confirmation",
                      "Type it again",
                      "new-password",
                      model.draft.confirmation,
                      model.isBusy,
                      (value) => {
                        model.draft.confirmation = value;
                      },
                    ),
                  ]
                : passwordField(
                    "connection-password-current",
                    "password",
                    "Master password",
                    "current-password",
                    model.password,
                    model.isBusy,
                    (value) => {
                      model.password = value;
                    },
                  ),
              model.error
                ? m("div", { id: "connection-password-error", role: "alert" }, m(InlineError, { message: model.error }))
                : null,
              m("div", { class: "flex items-center justify-end gap-2" }, [
                m(
                  Button,
                  { id: "connection-password-cancel", variant: "secondary", disabled: model.isBusy, onclick: cancel },
                  "Cancel",
                ),
                m(
                  ButtonSubmit,
                  { id: "connection-password-submit", disabled: model.isBusy },
                  model.isBusy
                    ? [m(Spinner, { size: "sm" }), "Working…"]
                    : isSetting
                      ? SET_MASTER_PASSWORD_LABEL
                      : "Continue",
                ),
              ]),
            ],
          ),
        ],
      );
    },
  };
}
