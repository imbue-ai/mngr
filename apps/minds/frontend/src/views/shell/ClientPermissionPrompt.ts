// The prompt a workspace's page raises when it first asks for a client
// permission (the client-permissions spec, section 5.5): Studio's own modal,
// drawn by this window over the workspace and naming the workspace the way the
// Permissions tab does, so it reads as Studio's and not the page's. What an
// answer does is written on the button that does it: with Remember checked the
// buttons read Allow and Don't allow and the answer is stored; unchecked they
// read Allow for this session and Don't allow this time, and nothing is (D12).
// An ask that may not be remembered has no checkbox and only the second pair
// of buttons. A workspace someone else shared is named by its owner's choice of
// name, so its prompt also says who shared it.
// Which ask is up, and what an answer does, is the model's
// (models/clientPermissions.ts); this only says it and takes the answer.

import m from "mithril";
import type {
  ClientPermissionAsk,
  ClientPermissionName,
} from "../../electron-bridge";
import type {
  ClientPermissionKeeper,
  ClientPermissionPromptModel,
} from "../../models/clientPermissions";
import { Button } from "../components/Button";
import { DialogCloseButton, Modal } from "../components/Modal";
import { Notice } from "../components/Notice";
import { Spinner } from "../components/Spinner";

/** What the title calls each capability. */
const CAPABILITY_NOUNS: Record<ClientPermissionName, string> = {
  microphone: "your microphone",
};

/** What the page is about to do with it. */
const PROMPT_USES: Record<ClientPermissionName, string> = {
  microphone: "This workspace's pages want to listen to an audio input.",
};

/** Where the answer applies, by where a remembered one is kept. */
const ANSWER_REACH: Record<ClientPermissionKeeper, string> = {
  computer: "The answer applies only on this computer.",
  account:
    "A remembered answer holds for your account, in every browser you use Imbue Studio in.",
};

/** The prompt's body: what the page wants, and where the answer applies,
 * which goes unsaid where the account would keep it but nothing here can. */
function promptBody(
  ask: ClientPermissionAsk,
  keptIn: ClientPermissionKeeper,
): string {
  const uses = PROMPT_USES[ask.permission];
  if (keptIn === "account" && !ask.isRememberable) return uses;
  return `${uses} ${ANSWER_REACH[keptIn]}`;
}

/** What the Remember checkbox says, by where it keeps the answer. */
const REMEMBER_LABELS: Record<ClientPermissionKeeper, string> = {
  computer: "Remember for this workspace on this computer",
  account: "Remember for this workspace",
};

export function clientPermissionPromptTitle(ask: ClientPermissionAsk): string {
  return `Allow "${ask.workspaceName}" to use ${CAPABILITY_NOUNS[ask.permission]}?`;
}

export interface ClientPermissionPromptAttrs {
  model: ClientPermissionPromptModel;
  /** The workspace's accent, as the titlebar paints it; null when unknown. */
  accent: string | null;
  /** Whose the workspace is, for one someone else shared with the user; null
   * for one of the user's own. */
  ownerNote: string | null;
}

export function ClientPermissionPrompt(): m.Component<ClientPermissionPromptAttrs> {
  return {
    view(vnode) {
      const { model, accent, ownerNote } = vnode.attrs;
      const ask = model.current;
      if (ask === null) return null;
      const { isRemembered, isBusy } = model;
      const isRememberFailed = model.errorMessage !== "";
      return m(
        Modal,
        {
          isOpen: true,
          onClose: () => model.dismiss(),
          size: "md",
          cardExtra: "relative",
          id: "client-permission-prompt",
        },
        [
          m(DialogCloseButton, { onClose: () => model.dismiss() }),
          m("div", { class: "flex flex-col gap-4" }, [
            m(
              "h2",
              {
                class:
                  "type-heading text-primary pr-8 flex items-center gap-2 min-w-0",
              },
              [
                accent === null
                  ? null
                  : m("span", {
                      class: "inline-block h-3 w-3 shrink-0 rounded-full",
                      style: `background-color: ${accent}`,
                      "aria-hidden": "true",
                    }),
                m(
                  "span",
                  { class: "min-w-0" },
                  clientPermissionPromptTitle(ask),
                ),
              ],
            ),
            ownerNote === null
              ? null
              : m(
                  "p#client-permission-prompt-owner",
                  { class: "type-body text-primary" },
                  ownerNote,
                ),
            m(
              "p",
              { class: "type-body text-secondary" },
              promptBody(ask, model.keptIn),
            ),
            isRememberFailed
              ? [
                  // The answer has reached main as a one-time one; only the
                  // remembering failed, and that is what is left to put away.
                  m(
                    Notice,
                    { variant: "error", role: "alert" },
                    model.errorMessage,
                  ),
                  m(
                    "div",
                    { class: "flex justify-end" },
                    m(
                      Button,
                      {
                        variant: "secondary",
                        id: "client-permission-prompt-close",
                        onclick: () => model.dismiss(),
                      },
                      "Close",
                    ),
                  ),
                ]
              : [
                  ask.isRememberable
                    ? m(
                        "label",
                        { class: "flex items-start gap-2 cursor-pointer" },
                        [
                          m("input", {
                            type: "checkbox",
                            id: "client-permission-prompt-remember",
                            class: "mt-1 shrink-0",
                            checked: isRemembered,
                            disabled: isBusy,
                            onchange: (event: Event) =>
                              model.setRemembered(
                                (event.target as HTMLInputElement).checked,
                              ),
                          }),
                          m(
                            "span",
                            { class: "type-body text-primary" },
                            REMEMBER_LABELS[model.keptIn],
                          ),
                        ],
                      )
                    : null,
                  m(
                    "div",
                    {
                      class:
                        "flex flex-wrap items-center justify-end gap-2 pt-1",
                    },
                    [
                      m(
                        Button,
                        {
                          variant: "secondary",
                          id: "client-permission-prompt-deny",
                          disabled: isBusy,
                          onclick: () => void model.choose("denied"),
                        },
                        model.pendingDecision === "denied"
                          ? m(Spinner, { size: "sm" })
                          : isRemembered
                            ? "Don't allow"
                            : "Don't allow this time",
                      ),
                      m(
                        Button,
                        {
                          variant: "primary",
                          id: "client-permission-prompt-allow",
                          disabled: isBusy,
                          onclick: () => void model.choose("granted"),
                        },
                        model.pendingDecision === "granted"
                          ? m(Spinner, { size: "sm" })
                          : isRemembered
                            ? "Allow"
                            : "Allow for this session",
                      ),
                    ],
                  ),
                ],
          ]),
        ],
      );
    },
  };
}
