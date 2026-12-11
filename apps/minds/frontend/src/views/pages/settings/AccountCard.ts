// The signed-in account's card on Settings' Account tab: its profile (picture,
// display name, email), the log-out action, the asynchronously-loaded
// plan/usage section, and the account's master password. Which account a
// window shows is the titlebar switcher's business, so the card has no default
// control.

import m from "mithril";
import { getAppContext } from "../../../app-context";
import { getPlatform } from "../../../platform/current";
import type { UiAccountEntry } from "../../../platform/feed/messages";
import type {
  AccountReadFailure,
  AccountSection,
  AccountsDetailModel,
} from "../../../models/accountsDetail";
import { accountReadError } from "../../../models/accountsDetail";
import type { AccountProfileModel } from "../../../models/accountProfile";
import type { ErrorAction } from "../../../models/errors";
import type { MasterPasswordSectionModel, NewPasswordDraft } from "../../../models/masterPassword";
import {
  CONFIRM_REMOVAL_LABEL,
  LOCKED_SENTENCE,
  MASTER_PASSWORD_SET_SENTENCE,
  NO_MASTER_PASSWORD_SENTENCE,
  REMOVAL_BLOCKED_SENTENCE,
  REMOVED_ELSEWHERE_SENTENCE,
  REMOVE_CONFIRMATION,
  SET_AGAIN_SENTENCE,
  masterPasswordReadError,
  removalBlockerLabel,
} from "../../../models/masterPassword";
import { MAX_DISPLAY_NAME_LENGTH } from "../../../platform/connector/profile";
import { Avatar } from "../../components/Avatar";
import { Button, ButtonSubmit } from "../../components/Button";
import { ErrorNotice, restartAppActions, updateAppActions } from "../../components/ErrorDisplay";
import { webLogin } from "../../../models/webLogin";
import { Card } from "../../components/Card";
import { Link } from "../../components/Link";
import { routeLinkAttrs } from "../../components/route-link";
import { FormLabel, Select, TextInput } from "../../components/FormControls";
import { InlineError } from "../../components/errorDesign";
import { Spinner } from "../../components/Spinner";
import { renderSwitch, renderSwitchWord } from "../../components/Switch";
import { ProfilePictureDialog } from "./ProfilePictureDialog";

interface AccountCardAttrs {
  model: AccountsDetailModel;
  account: UiAccountEntry;
}

// Shared plan copy (mirrors the hosted signup page's plan selector -- keep in
// sync with SIGNUP_PLANS in apps/remote_service_connector/frontend/src/plans.ts).
const PLAN_DESCRIPTION_BY_NAME: Record<string, string> = {
  explorer:
    "2 free cloud workspaces. You agree to share product data from those workspaces with Imbue " +
    "to help improve Imbue Studio.",
  free:
    "1 free cloud workspace. Your workspace may be paused when idle. Availability depends on host " +
    "capacity: if hosts run out, this plan is limited first. Our goal is to make your data private " +
    "and secure.",
};

// The stored plan name "free" is shown to people as "Limited".
const PLAN_LABEL_BY_NAME: Record<string, string> = { free: "Limited" };

function planLabel(planName: string): string {
  return (
    PLAN_LABEL_BY_NAME[planName] ??
    planName.charAt(0).toUpperCase() + planName.slice(1)
  );
}

// Switching TO explorer is the analytics consent, so it needs an explicit
// affirmative agreement, not just a dropdown pick.
const EXPLORER_AGREEMENT_COPY =
  "I agree to the privacy policy for the Explorer edition, which includes sharing product data " +
  "from my workspace with Imbue.";

function pendingPlanDetails(
  view: { plan_name: string },
  privacyPolicyUrl: string,
  selectedPlan: string,
  isAgreementChecked: boolean,
  onAgreementChange: (isChecked: boolean) => void,
): m.Children {
  if (selectedPlan === view.plan_name) return null;
  const description = PLAN_DESCRIPTION_BY_NAME[selectedPlan];
  if (description === undefined && selectedPlan !== "explorer") return null;
  const learnMore = privacyPolicyUrl
    ? m(
        Link,
        {
          href: privacyPolicyUrl,
          target: "_blank",
          rel: "noopener",
          extra: "type-helper",
        },
        "Learn more.",
      )
    : null;
  return m("div", { class: "mb-2" }, [
    description !== undefined
      ? m("p", { class: "type-helper text-tertiary mb-1" }, [
          description,
          " ",
          learnMore,
        ])
      : null,
    selectedPlan === "explorer"
      ? m(
          "label",
          {
            class:
              "flex items-start gap-2 type-helper text-secondary cursor-pointer",
          },
          [
            m("input", {
              id: "explorer-agreement-checkbox",
              type: "checkbox",
              checked: isAgreementChecked,
              class: "mt-0.5 cursor-pointer",
              onchange: (event: Event) => {
                onAgreementChange((event.target as HTMLInputElement).checked);
              },
            }),
            m("span", EXPLORER_AGREEMENT_COPY),
          ],
        )
      : null,
  ]);
}

/** The buttons that fit a failure of the card's kind: what the user can do
 * about it, with `tryAgain` where a second try could go differently. */
function failureRemedyActions(kind: AccountReadFailure["kind"], tryAgain: ErrorAction[]): ErrorAction[] {
  switch (kind) {
    case "SESSION_REJECTED":
      return [
        {
          label: "Sign in",
          onclick: () => void webLogin.start("", { isClosedOnSignIn: true }),
        },
        ...tryAgain,
      ];
    case "WINDOW_LOGIN_LAPSED":
      return restartAppActions();
    case "CLIENT_TOO_OLD":
      return updateAppActions();
    case "NOT_CONFIGURED":
      return [];
    case "EMAIL_NOT_VERIFIED":
    case "NOT_SIGNED_IN":
    case "FAILED":
      return tryAgain;
  }
}

/** A card section that could not be read: the sentence for why, and the
 * button that fits it. */
function readFailureNotice(
  id: string,
  section: AccountSection,
  failure: AccountReadFailure,
  retry: () => void,
): m.Children {
  const actions = failureRemedyActions(failure.kind, [{ label: "Try again", onclick: retry }]);
  return m(ErrorNotice, { id, error: accountReadError(section, failure), actions });
}

/** The plan and notification reads' failure, when both failed for the same
 * reason: the card shows it once, over both sections. */
function sharedReadFailure(
  model: AccountsDetailModel,
  userId: string,
): AccountReadFailure | null {
  const plan = model.planStateFor(userId);
  const preferences = model.notificationPreferencesFor(userId);
  if (!plan.isLoaded || !preferences.isLoaded) return null;
  const planFailure = plan.isUnavailable || plan.planView === null ? (plan.readFailure ?? FAILED_UNKNOWN) : null;
  const notificationFailure = preferences.channels === null ? (preferences.readFailure ?? FAILED_UNKNOWN) : null;
  if (planFailure === null || notificationFailure === null || planFailure.kind !== notificationFailure.kind) {
    return null;
  }
  const details = [...new Set([planFailure.details, notificationFailure.details])].filter((part) => part !== "");
  return { kind: planFailure.kind, details: details.join("\n\n") };
}

const FAILED_UNKNOWN: AccountReadFailure = { kind: "FAILED", details: "" };

function planSection(
  model: AccountsDetailModel,
  account: UiAccountEntry,
  selectedPlanByUserId: Map<string, string>,
  isExplorerAgreementCheckedByUserId: Map<string, boolean>,
): m.Children {
  const plan = model.planStateFor(account.user_id);
  if (!plan.isLoaded) {
    return m(
      "div",
      { class: "flex items-center gap-2 type-helper text-tertiary" },
      [m(Spinner, { size: "sm" }), "Loading plan and usage…"],
    );
  }
  if (plan.isUnavailable || plan.planView === null) {
    return readFailureNotice(
      `account-plan-error-${account.user_id}`,
      "plan",
      plan.readFailure ?? FAILED_UNKNOWN,
      () => void model.loadPlan(account.user_id),
    );
  }
  const view = plan.planView;
  const trim = plan.trimStatus;
  const isTrimRunning = trim?.is_running === true;
  const isTrimUnfinished = trim !== null && !trim.is_running && trim.error_detail !== "";
  // The draft lives in component state (keyed by user_id): a per-render
  // local would be reset by the redraw that follows the select's onchange.
  const selectedPlan =
    selectedPlanByUserId.get(account.user_id) ?? view.plan_name;
  const isAgreementChecked =
    isExplorerAgreementCheckedByUserId.get(account.user_id) === true;
  const isAgreementNeeded =
    selectedPlan === "explorer" && selectedPlan !== view.plan_name;
  const isSwitchingPlan = model.isSwitchingPlan(account.user_id);
  return m("div", [
    m("div", { class: "flex items-center justify-between mb-2" }, [
      m("div", { class: "flex items-center gap-2 type-label text-secondary" }, [
        m("span", [
          "Plan: ",
          m(
            "span",
            { class: "font-semibold text-primary" },
            view.plan_display_name,
          ),
        ]),
        plan.isRefreshing
          ? m(Spinner, {
              size: "sm",
              extra: "opacity-50",
              "aria-hidden": "false",
              role: "status",
              "aria-label": "Refreshing plan and usage",
              title: "Refreshing plan and usage",
            })
          : plan.isRefreshFailed
            ? m("span", { class: "type-helper text-tertiary" }, [
                "Couldn't refresh -- these figures may be out of date. ",
                m(
                  "button",
                  {
                    type: "button",
                    class:
                      "bg-transparent border-0 p-0 type-helper text-accent hover:underline cursor-pointer",
                    onclick: () => void model.loadPlan(account.user_id),
                  },
                  "Try again",
                ),
              ])
            : null,
      ]),
      view.available_plans.length > 1
        ? m("div", { class: "flex items-center gap-2" }, [
            m(
              Select,
              {
                name: "plan",
                width: "w-32",
                onchange: (event: Event) => {
                  selectedPlanByUserId.set(
                    account.user_id,
                    (event.target as HTMLSelectElement).value,
                  );
                  // A new pick invalidates a previously-checked agreement.
                  isExplorerAgreementCheckedByUserId.delete(account.user_id);
                },
              },
              view.available_plans.map((plan_name) =>
                m(
                  "option",
                  { value: plan_name, selected: plan_name === selectedPlan },
                  planLabel(plan_name),
                ),
              ),
            ),
            m(
              Button,
              {
                variant: "secondary",
                // Enabled only for an actual change: a pick equal to the
                // current plan (the resting state), a missing explorer
                // agreement, or an in-flight switch all refuse.
                disabled:
                  selectedPlan === view.plan_name ||
                  (isAgreementNeeded && !isAgreementChecked) ||
                  isSwitchingPlan,
                onclick: () =>
                  void model.switchPlan(
                    account.user_id,
                    account.email,
                    selectedPlan,
                    planLabel(selectedPlan),
                  ),
              },
              isSwitchingPlan
                ? [m(Spinner, { size: "sm" }), "Switching…"]
                : "Switch plan",
            ),
          ])
        : null,
    ]),
    pendingPlanDetails(
      view,
      plan.privacyPolicyUrl,
      selectedPlan,
      isAgreementChecked,
      (isChecked) => {
        isExplorerAgreementCheckedByUserId.set(account.user_id, isChecked);
      },
    ),
    m(
      "table",
      { class: "w-full type-helper" },
      m(
        "tbody",
        view.usage_rows.map((row) =>
          m("tr", [
            m("td", { class: "py-0.5 pr-4 text-secondary" }, row.label),
            m(
              "td",
              { class: "py-0.5 pr-4 text-primary whitespace-nowrap" },
              `${row.used} of ${row.limit}`,
            ),
            m("td", { class: "py-0.5 text-tertiary" }, row.note),
          ]),
        ),
      ),
    ),
    // Backups are trimmed from the user's computer, which holds what reads them.
    !getPlatform().capabilities.hasComputer
      ? null
      : isTrimUnfinished
      ? m(ErrorNotice, {
          id: `trim-error-${account.user_id}`,
          error: { message: trim.detail, details: trim.error_detail },
          actions: [{ label: "Try again", onclick: () => void model.trimBackups(account.user_id) }],
        })
      : view.is_over_storage_quota || trim !== null
      ? m("div", { class: "mt-2 flex items-center gap-3" }, [
          view.is_over_storage_quota && !isTrimRunning
            ? m(
                Button,
                {
                  variant: "secondary",
                  onclick: () => void model.trimBackups(account.user_id),
                },
                "Free up backup space",
              )
            : null,
          trim !== null
            ? m("span", { class: "type-helper text-tertiary" }, trim.detail)
            : view.is_over_storage_quota
              ? m(
                  "span",
                  { class: "type-helper text-tertiary" },
                  "Removes the oldest backups (each workspace keeps its latest) until you are back under the limit.",
                )
              : null,
        ])
      : null,
    view.is_over_storage_quota || view.is_at_bucket_quota
      ? m(
          "div",
          { class: "mt-2" },
          m(
            Link,
            {
              extra: "type-helper",
              ...routeLinkAttrs(
                getAppContext().shell.hubRoute("/workspaces/destroyed"),
              ),
            },
            "Review destroyed workspace backups →",
          ),
        )
      : null,
    view.is_sharing_workspaces
      ? m(
          "div",
          { class: "mt-2" },
          m(
            Link,
            {
              id: "account-shared-workspaces-link",
              extra: "type-helper",
              ...routeLinkAttrs(
                getAppContext().shell.hubRoute("/workspaces/shared"),
              ),
            },
            "Review shared workspaces →",
          ),
        )
      : null,
  ]);
}

const EMAIL_NOTIFICATIONS_LABEL = "Receive email notifications?";

/** The account's notification email, on or off. Invitations to shared
 * workspaces ride this switch; the email an account needs, such as a password
 * reset, never does. */
function notificationSection(
  model: AccountsDetailModel,
  account: UiAccountEntry,
): m.Children {
  const preferences = model.notificationPreferencesFor(account.user_id);
  if (!preferences.isLoaded)
    return m(
      "div",
      { class: "flex items-center gap-2 type-helper text-tertiary" },
      [m(Spinner, { size: "sm" }), "Loading notification settings…"],
    );
  if (preferences.channels === null)
    return readFailureNotice(
      `account-notifications-error-${account.user_id}`,
      "notifications",
      preferences.readFailure ?? FAILED_UNKNOWN,
      () => void model.loadNotificationPreferences(account.user_id),
    );
  const isEnabled = preferences.channels.email_enabled;
  return m("div", { class: "flex items-center justify-between gap-4" }, [
    m("div", [
      m(
        "div",
        { class: "type-label text-secondary" },
        EMAIL_NOTIFICATIONS_LABEL,
      ),
      m(
        "div",
        { class: "type-helper text-tertiary" },
        "Invitations to workspaces shared with you, and other notifications. " +
          "Emails your account needs, such as password resets, are always sent.",
      ),
    ]),
    m("span", { class: "flex shrink-0 items-center gap-2" }, [
      renderSwitch({
        isOn: isEnabled,
        label: EMAIL_NOTIFICATIONS_LABEL,
        isWaiting: preferences.isWriting,
        isDisabled: preferences.isWriting,
        data: { "data-email-notifications": account.user_id },
        onFlip: (isOn) => void model.setEmailNotifications(account.user_id, isOn),
      }),
      renderSwitchWord({ isOn: isEnabled }),
    ]),
  ]);
}

/** A new password's two fields, which a set and a change both take. */
function newPasswordFields(draft: NewPasswordDraft, passwordLabel: string, isBusy: boolean): m.Children {
  const field = (id: string, name: keyof NewPasswordDraft, label: string): m.Children =>
    m("div", [
      m(FormLabel, { target: id }, label),
      m(TextInput, {
        id,
        name,
        type: "password",
        autocomplete: "new-password",
        required: true,
        disabled: isBusy,
        value: draft[name],
        oninput: (event: InputEvent) => {
          draft[name] = (event.target as HTMLInputElement).value;
        },
      }),
    ]);
  return [
    field("master-password-new", "password", passwordLabel),
    field("master-password-confirm", "confirmation", "Type it again"),
  ];
}

/** A form of the section: it submits on Enter, and what it sends is the model's to hold. */
function sectionForm(id: string, submit: () => void, children: m.Children): m.Children {
  return m(
    "form",
    {
      id,
      class: "flex flex-col gap-2 max-w-sm",
      onsubmit: (event: Event) => {
        event.preventDefault();
        submit();
      },
    },
    children,
  );
}

function setForm(section: MasterPasswordSectionModel): m.Children {
  return sectionForm("master-password-set-form", () => void section.set(), [
    newPasswordFields(section.draft, "Master password", section.isBusy),
    m(
      "div",
      m(
        ButtonSubmit,
        { id: "master-password-set-btn", variant: "secondary", disabled: section.isBusy },
        section.isBusy ? [m(Spinner, { size: "sm" }), "Setting…"] : "Set master password",
      ),
    ),
  ]);
}

function changeForm(section: MasterPasswordSectionModel): m.Children {
  return sectionForm("master-password-change-form", () => void section.change(), [
    newPasswordFields(section.draft, "New master password", section.isBusy),
    m(
      "div",
      m(
        ButtonSubmit,
        { id: "master-password-change-btn", variant: "secondary", disabled: section.isBusy },
        "Change master password",
      ),
    ),
  ]);
}

/** The Remove button, held while anything stands in the way of a removal, with what does listed beside it. */
function removal(section: MasterPasswordSectionModel): m.Children {
  const blockers = section.removalBlockers;
  return m("div", { class: "mt-3" }, [
    blockers.length > 0
      ? m("div", { id: "master-password-removal-blocked", class: "mb-2 type-helper text-tertiary" }, [
          m("p", REMOVAL_BLOCKED_SENTENCE),
          m(
            "ul",
            { class: "m-0 mt-1 list-disc pl-4" },
            blockers.map((blocker) =>
              m("li", { key: `${blocker.kind}:${blocker.id}` }, removalBlockerLabel(blocker)),
            ),
          ),
        ])
      : null,
    m(
      Button,
      {
        id: "master-password-remove-btn",
        variant: "danger",
        disabled: section.isBusy || blockers.length > 0,
        onclick: () => {
          if (window.confirm(REMOVE_CONFIRMATION)) void section.remove();
        },
      },
      "Remove master password",
    ),
  ]);
}

/** The two ways on from a master password that was removed elsewhere: follow the removal, or set one again. */
function removedElsewhere(section: MasterPasswordSectionModel): m.Children {
  return [
    m(
      "div",
      { class: "mb-3" },
      m(
        Button,
        {
          id: "master-password-confirm-removal-btn",
          variant: "secondary",
          disabled: section.isBusy,
          onclick: () => void section.confirmRemoval(),
        },
        CONFIRM_REMOVAL_LABEL,
      ),
    ),
    m("p", { class: "type-helper text-tertiary mb-2" }, SET_AGAIN_SENTENCE),
    setForm(section),
  ];
}

function unlockForm(section: MasterPasswordSectionModel): m.Children {
  return sectionForm("master-password-unlock-form", () => void section.unlock(), [
    m("div", [
      m(FormLabel, { target: "master-password-unlock" }, "Master password"),
      m(TextInput, {
        id: "master-password-unlock",
        name: "password",
        type: "password",
        autocomplete: "current-password",
        required: true,
        disabled: section.isBusy,
        value: section.unlockPassword,
        oninput: (event: InputEvent) => {
          section.unlockPassword = (event.target as HTMLInputElement).value;
        },
      }),
    ]),
    getPlatform().capabilities.hasKeyRememberChoice
      ? m("label", { class: "flex items-center gap-2 type-body text-secondary" }, [
          m("input", {
            id: "master-password-remember",
            type: "checkbox",
            checked: section.isRemembered,
            onchange: (event: Event) => {
              section.isRemembered = (event.target as HTMLInputElement).checked;
            },
          }),
          "Remember on this device",
        ])
      : null,
    m(
      "div",
      m(
        ButtonSubmit,
        { id: "master-password-unlock-btn", variant: "secondary", disabled: section.isBusy },
        section.isBusy ? [m(Spinner, { size: "sm" }), "Unlocking…"] : "Unlock",
      ),
    ),
  ]);
}

/** The account's master password: whether it has one, and the forms that set, change, remove and enter it. */
function masterPasswordSection(section: MasterPasswordSectionModel): m.Children {
  const status = section.status;
  const sentence = (text: string): m.Children => m("p", { class: "type-helper text-tertiary mb-2" }, text);
  let body: m.Children;
  if (!section.isLoaded) {
    body = m("div", { class: "flex items-center gap-2 type-helper text-tertiary" }, [
      m(Spinner, { size: "sm" }),
      "Loading master password…",
    ]);
  } else if (status === null) {
    body =
      section.readRefusal === null
        ? null
        : m(ErrorNotice, {
            id: "master-password-read-error",
            error: masterPasswordReadError(section.readRefusal),
            actions: [{ label: "Try again", onclick: () => void section.read() }],
          });
  } else if (status.state === "NOT_SET") {
    body = [sentence(NO_MASTER_PASSWORD_SENTENCE), setForm(section)];
  } else if (status.state === "SET") {
    body = [sentence(MASTER_PASSWORD_SET_SENTENCE), changeForm(section), removal(section)];
  } else if (status.state === "REMOVED_ELSEWHERE") {
    body = [sentence(REMOVED_ELSEWHERE_SENTENCE), removedElsewhere(section)];
  } else {
    body = [sentence(LOCKED_SENTENCE), unlockForm(section)];
  }
  return m(
    "div",
    {
      id: "master-password-section",
      "data-master-password-state": !section.isLoaded ? "LOADING" : (status?.state ?? "UNREADABLE"),
    },
    [
      m("div", { class: "type-label text-secondary mb-1" }, "Master password"),
      body,
      section.error
        ? m(
            "div",
            { id: "master-password-error", role: "alert", class: "mt-2" },
            m(InlineError, { message: section.error }),
          )
        : null,
    ],
  );
}

const PROFILE_PICTURE_FILE_INPUT_ID = "profile-picture-file";

/** Why the profile's last change was not made, with the remedy that fits it. */
function profileFailureNotice(profile: AccountProfileModel): m.Children {
  const failure = profile.failure;
  if (failure === null) return null;
  if (failure.kind === "REFUSED") {
    return m("div", { id: "profile-refusal", role: "alert" }, m(InlineError, { message: failure.error.message }));
  }
  const tryAgain: ErrorAction[] = profile.retry === null ? [] : [{ label: "Try again", onclick: profile.retry }];
  const actions = failureRemedyActions(failure.kind, tryAgain);
  return m(ErrorNotice, { id: "profile-error", error: failure.error, actions });
}

/** The account's picture, display name and email, with the controls that change the first two. */
function profileBlock(
  profile: AccountProfileModel,
  account: UiAccountEntry,
  onPictureChosen: (file: File) => void,
): m.Children {
  const shown = profile.shown(account);
  const isBusy = profile.busy !== null;
  const label = shown.displayName || account.email;
  return m("div", { id: "account-profile", class: "flex flex-col gap-3" }, [
    m("div", { class: "flex items-start gap-4" }, [
      m("div", { class: "flex shrink-0 flex-col items-center gap-2" }, [
        m(Avatar, { id: "profile-picture", src: shown.pictureUrl || null, label, size: 64 }),
        m("input", {
          id: PROFILE_PICTURE_FILE_INPUT_ID,
          type: "file",
          accept: "image/*",
          class: "hidden",
          onchange: (event: Event) => {
            const input = event.target as HTMLInputElement;
            const file = input.files?.[0];
            // Cleared so that choosing the same file again is still a change.
            input.value = "";
            if (file !== undefined) onPictureChosen(file);
          },
        }),
        m(
          Button,
          {
            id: "profile-picture-change",
            variant: "secondary",
            disabled: isBusy,
            onclick: () => document.getElementById(PROFILE_PICTURE_FILE_INPUT_ID)?.click(),
          },
          profile.busy === "PICTURE" ? [m(Spinner, { size: "sm" }), "Saving…"] : "Change photo",
        ),
        shown.pictureUrl !== ""
          ? m(
              Button,
              {
                id: "profile-picture-remove",
                variant: "ghost",
                disabled: isBusy,
                onclick: () => void profile.removePicture(account),
              },
              profile.busy === "REMOVE_PICTURE" ? [m(Spinner, { size: "sm" }), "Removing…"] : "Remove photo",
            )
          : null,
      ]),
      m(
        "form",
        {
          id: "profile-name-form",
          class: "flex min-w-0 flex-1 flex-col gap-2",
          onsubmit: (event: Event) => {
            event.preventDefault();
            void profile.saveName(account);
          },
        },
        [
          m("div", [
            m(FormLabel, { target: "profile-name" }, "Name"),
            m("div", { class: "flex items-center gap-2" }, [
              m(TextInput, {
                id: "profile-name",
                name: "display_name",
                autocomplete: "name",
                maxlength: MAX_DISPLAY_NAME_LENGTH,
                disabled: isBusy,
                value: profile.nameFieldValue(account),
                oninput: (event: InputEvent) => {
                  profile.nameDraft = (event.target as HTMLInputElement).value;
                },
              }),
              m(
                ButtonSubmit,
                { id: "profile-name-save", variant: "secondary", disabled: isBusy || !profile.isNameChanged(account) },
                profile.busy === "NAME" ? [m(Spinner, { size: "sm" }), "Saving…"] : "Save",
              ),
            ]),
          ]),
          m("div", [
            m("div", { id: "account-email", class: "type-body text-primary truncate" }, account.email),
            m("div", { class: "type-helper text-tertiary" }, `${account.workspace_count} workspace(s)`),
          ]),
        ],
      ),
    ]),
    profile.pictureProblem !== ""
      ? m("div", { id: "profile-picture-problem", role: "alert" }, m(InlineError, { message: profile.pictureProblem }))
      : null,
    profileFailureNotice(profile),
  ]);
}

export function AccountCard(): m.Component<AccountCardAttrs> {
  const selectedPlanByUserId = new Map<string, string>();
  const isExplorerAgreementCheckedByUserId = new Map<string, boolean>();
  // The image chosen for a new picture, while its crop dialog is open.
  let pictureToCrop: File | null = null;
  return {
    oninit(vnode) {
      void vnode.attrs.model.masterPasswordFor(vnode.attrs.account.user_id).open();
    },
    view(vnode) {
      const { model, account } = vnode.attrs;
      const profile = model.profileFor(account.user_id);
      const sharedFailure = sharedReadFailure(model, account.user_id);
      return m(Card, [
        m(ProfilePictureDialog, {
          file: pictureToCrop,
          onUse: (picture: Blob) => {
            pictureToCrop = null;
            void profile.setPicture(account, picture);
          },
          onCancel: () => {
            pictureToCrop = null;
          },
          onRefused: (sentence: string) => {
            pictureToCrop = null;
            profile.refusePicture(sentence);
          },
        }),
        m("div", { class: "flex items-start justify-between gap-4" }, [
          m(
            "div",
            { class: "min-w-0 flex-1" },
            profileBlock(profile, account, (file) => {
              profile.refusePicture("");
              pictureToCrop = file;
            }),
          ),
          m("div", { class: "flex shrink-0 gap-2" }, [
            m(
              Button,
              {
                variant: "danger",
                disabled: model.isLoggingOut(account.user_id),
                onclick: () =>
                  void model.logOut(account.user_id, account.email),
              },
              model.isLoggingOut(account.user_id)
                ? [m(Spinner, { size: "sm" }), "Logging out…"]
                : "Log out",
            ),
          ]),
        ]),
        sharedFailure !== null
          ? m(
              "div",
              { class: "mt-3 pt-3 border-t border-default" },
              readFailureNotice(
                `account-read-error-${account.user_id}`,
                "plan-and-notifications",
                sharedFailure,
                () => {
                  void model.loadPlan(account.user_id);
                  void model.loadNotificationPreferences(account.user_id);
                },
              ),
            )
          : [
              m(
                "div",
                { class: "mt-3 pt-3 border-t border-default" },
                planSection(
                  model,
                  account,
                  selectedPlanByUserId,
                  isExplorerAgreementCheckedByUserId,
                ),
              ),
              m(
                "div",
                { class: "mt-3 pt-3 border-t border-default" },
                notificationSection(model, account),
              ),
            ],
        m(
          "div",
          { class: "mt-3 pt-3 border-t border-default" },
          masterPasswordSection(model.masterPasswordFor(account.user_id)),
        ),
      ]);
    },
  };
}
