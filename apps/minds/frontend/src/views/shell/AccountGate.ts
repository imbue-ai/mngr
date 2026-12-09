// The page drawn in place of the app while something stands between it and
// its account: what stands in the way, and the way past it.

import m from "mithril";
import type { AccountGateModel } from "../../models/accountGate";
import { desktopUsedPhrase } from "../../models/accountGate";
import type { BlockingDesktop } from "../../platform/account/access";
import { CONFIRM_REMOVAL_LABEL } from "../../models/masterPassword";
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

/** The account's desktops that keep the web closed to it: one in a sentence,
 * several as a list. */
function desktopsUsed(desktops: readonly BlockingDesktop[]): m.Children {
  if (desktops.length === 1)
    return m(
      "p",
      { id: "account-gate-desktops", class: "mt-2 type-body text-secondary" },
      `This account was used from ${desktopUsedPhrase(desktops[0])}.`,
    );
  return [
    m(
      "p",
      { class: "mt-2 type-body text-secondary" },
      "This account was used from these computers:",
    ),
    m(
      "ul",
      {
        id: "account-gate-desktops",
        class: "mt-2 list-disc pl-6 type-body text-secondary",
      },
      desktops.map((desktop) => m("li", desktopUsedPhrase(desktop))),
    ),
  ];
}

/** The button that asks the connector about the account's desktops again. */
function tryAgainButton(model: AccountGateModel): m.Children {
  return m(
    "div",
    { class: "mt-4" },
    m(
      Button,
      {
        id: "account-gate-try-again",
        variant: "primary",
        onclick: () => void model.read(),
      },
      "Try again",
    ),
  );
}

function desktopTooOld(
  model: AccountGateModel,
  minimumDesktopVersion: string,
  desktops: readonly BlockingDesktop[],
): m.Children {
  return [
    m(
      "h1",
      { class: "type-heading text-primary" },
      "Update Imbue Studio on your other computers first.",
    ),
    desktopsUsed(desktops),
    m(
      "p",
      { id: "account-gate-minimum", class: "mt-2 type-body text-secondary" },
      `The web needs every computer you use this account from to run Imbue Studio ${minimumDesktopVersion} or later, so that they all understand the same workspaces. Open Imbue Studio there and let it update, then try again.`,
    ),
    tryAgainButton(model),
  ];
}

function desktopRequired(
  model: AccountGateModel,
  minimumDesktopVersion: string,
): m.Children {
  return [
    m(
      "h1",
      { class: "type-heading text-primary" },
      "Open Imbue Studio on your computer first.",
    ),
    m(
      "p",
      { id: "account-gate-minimum", class: "mt-2 type-body text-secondary" },
      `The web needs every computer you use this account from to run Imbue Studio ${minimumDesktopVersion} or later. Open the app, let it update, then try again.`,
    ),
    tryAgainButton(model),
  ];
}

function removedNotice(model: AccountGateModel, email: string): m.Children {
  return m("div", { id: "account-gate-removed", class: "flex flex-col gap-3" }, [
    m(
      "h1",
      { class: "type-heading text-primary" },
      "Your master password is no longer set",
    ),
    m(
      "p",
      { class: "type-body text-secondary" },
      `${email} had a master password in this browser, and Imbue Studio now has none stored for it. It was removed on another device, or reset.`,
    ),
    m(
      "p",
      { class: "type-body text-secondary" },
      "If that was not you, sign out of all devices from your account page before you continue. You can set a new master password afterwards, under Settings > Account.",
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
      Button,
      {
        id: "account-gate-confirm-removal",
        variant: "primary",
        disabled: model.isBusy,
        onclick: () => void model.confirmRemoval(),
      },
      model.isBusy ? "Working…" : CONFIRM_REMOVAL_LABEL,
    ),
  ]);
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
              : state.kind === "DESKTOP_TOO_OLD"
                ? desktopTooOld(
                    model,
                    state.minimumDesktopVersion,
                    state.blockingClients,
                  )
                : state.kind === "DESKTOP_REQUIRED"
                  ? desktopRequired(model, state.minimumDesktopVersion)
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
                  : state.kind === "MASTER_PASSWORD_REMOVED"
                    ? removedNotice(model, state.email)
                  : lockedForm(model, state.email);
      return m(
        "div",
        { id: "account-gate", class: "h-screen bg-surface-app" },
        m(PageNarrowContainer, body),
      );
    },
  };
}
