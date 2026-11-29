// The page drawn in place of the app while something stands between it and
// its account: a way to sign in, or the master password that unlocks the
// account's workspace keys in this browser.

import m from "mithril";
import type { AccountGateModel } from "../../models/accountGate";
import { Button, ButtonLink, ButtonSubmit } from "../components/Button";
import { INPUT_BASE } from "../components/constants";
import { PageNarrowContainer } from "../components/Layout";
import { Spinner } from "../components/Spinner";

export interface AccountGateAttrs {
  model: AccountGateModel;
}

const INPUT_CLASS = `w-full leading-tight rounded-md ${INPUT_BASE}`;

function passwordInput(
  id: string,
  placeholder: string,
  autocomplete: string,
  value: string,
  onInput: (value: string) => void,
  isFocused: boolean,
): m.Children {
  return m("input", {
    id,
    type: "password",
    class: INPUT_CLASS,
    placeholder,
    autocomplete,
    value,
    oncreate: (vnode: m.VnodeDOM) => {
      if (isFocused) (vnode.dom as HTMLInputElement).focus();
    },
    oninput: (event: InputEvent) =>
      onInput((event.target as HTMLInputElement).value),
  });
}

function lockedForm(model: AccountGateModel, email: string): m.Children {
  const isSetting = model.isSettingPassword;
  return m(
    "form",
    {
      id: "account-gate-form",
      class: "flex flex-col gap-3",
      onsubmit: (event: Event) => {
        event.preventDefault();
        void model.submit();
      },
    },
    [
      m(
        "h1",
        { class: "type-heading text-primary" },
        isSetting ? "Set a master password" : "Unlock your workspaces",
      ),
      m(
        "p",
        { class: "type-body text-secondary" },
        isSetting
          ? `Your workspaces' keys are encrypted with a master password that only you know, so Imbue cannot read them. Choose one for ${email}; you will need it on every device you use.`
          : `Enter the master password for ${email} to unlock your workspaces' keys in this tab.`,
      ),
      passwordInput(
        "account-gate-password",
        "Master password",
        isSetting ? "new-password" : "current-password",
        model.password,
        (value) => {
          model.password = value;
        },
        true,
      ),
      isSetting
        ? passwordInput(
            "account-gate-confirm",
            "Confirm master password",
            "new-password",
            model.confirmPassword,
            (value) => {
              model.confirmPassword = value;
            },
            false,
          )
        : null,
      m(
        "label",
        { class: "flex items-center gap-2 type-body text-secondary" },
        [
          m("input", {
            id: "account-gate-remember",
            type: "checkbox",
            checked: model.isRemembered,
            onchange: (event: Event) => {
              model.isRemembered = (event.target as HTMLInputElement).checked;
            },
          }),
          "Remember on this device",
        ],
      ),
      model.error
        ? m(
            "p",
            {
              id: "account-gate-error",
              class: "type-helper text-important",
              role: "alert",
            },
            model.error,
          )
        : null,
      m(
        ButtonSubmit,
        { id: "account-gate-submit", disabled: model.isBusy, block: true },
        model.isBusy
          ? "Working…"
          : isSetting
            ? "Set master password"
            : "Unlock",
      ),
    ],
  );
}

export function AccountGate(): m.Component<AccountGateAttrs> {
  return {
    view(vnode) {
      const { model } = vnode.attrs;
      const state = model.state;
      const body =
        state.kind === "LOADING"
          ? m(
              "div",
              { class: "flex justify-center" },
              m(Spinner, { size: "lg" }),
            )
          : state.kind === "SIGNED_OUT"
            ? [
                m(
                  "h1",
                  { class: "type-heading text-primary" },
                  "Sign in to Imbue Studio",
                ),
                m(
                  "p",
                  { class: "mt-2 type-body text-secondary" },
                  "Sign in to open your workspaces from this browser.",
                ),
                m(
                  "div",
                  { class: "mt-4" },
                  m(
                    ButtonLink,
                    {
                      id: "account-gate-sign-in",
                      variant: "primary",
                      href: state.signInUrl,
                    },
                    "Sign in",
                  ),
                ),
              ]
            : state.kind === "UNREACHABLE"
              ? [
                  m(
                    "h1",
                    { class: "type-heading text-primary" },
                    "Can't reach Imbue Studio",
                  ),
                  m(
                    "p",
                    {
                      id: "account-gate-unreachable",
                      class: "mt-2 type-body text-secondary",
                    },
                    state.detail,
                  ),
                  m(
                    "div",
                    { class: "mt-4" },
                    m(
                      Button,
                      { variant: "primary", onclick: () => void model.read() },
                      "Try again",
                    ),
                  ),
                ]
              : lockedForm(model, state.email);
      return m(
        "div",
        { id: "account-gate", class: "h-screen bg-surface-app" },
        m(PageNarrowContainer, body),
      );
    },
  };
}
