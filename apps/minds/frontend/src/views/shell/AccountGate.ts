// The page drawn in place of the app while something stands between it and
// its account: what stands in the way, and the way past it.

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

function lockedForm(model: AccountGateModel, email: string): m.Children {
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
        "Enter your master password",
      ),
      m(
        "p",
        { class: "type-body text-secondary" },
        `The synced keys of ${email} are encrypted with your master password, which Imbue never sees. Enter it to unlock them here.`,
      ),
      m("input", {
        id: "account-gate-password",
        type: "password",
        class: INPUT_CLASS,
        placeholder: "Master password",
        autocomplete: "current-password",
        value: model.password,
        oncreate: (vnode: m.VnodeDOM) => {
          (vnode.dom as HTMLInputElement).focus();
        },
        oninput: (event: InputEvent) => {
          model.password = (event.target as HTMLInputElement).value;
        },
      }),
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
        model.isBusy ? "Working…" : "Unlock",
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
            : state.kind === "UNVERIFIED"
              ? [
                  m(
                    "h1",
                    { class: "type-heading text-primary" },
                    "Verify your email",
                  ),
                  m(
                    "p",
                    {
                      id: "account-gate-unverified",
                      class: "mt-2 type-body text-secondary",
                    },
                    `Imbue Studio opens your workspaces once ${state.email} is verified. Follow the link we emailed you.`,
                  ),
                  m(
                    "div",
                    { class: "mt-4" },
                    m(
                      ButtonLink,
                      {
                        id: "account-gate-verify",
                        variant: "primary",
                        href: state.verifyUrl,
                      },
                      "Continue",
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
                        {
                          variant: "primary",
                          onclick: () => void model.read(),
                        },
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
