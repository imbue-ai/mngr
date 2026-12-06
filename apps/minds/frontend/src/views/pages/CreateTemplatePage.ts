// Create from Template (GET /create/template?git_url=...): the landing
// stepper for a template deeplink, a numbered vertical stepper that shows
// ONE step at a time (completed steps collapse to their number + a one-line
// summary, click to reopen). Port of TemplateCreate.jinja.
//
//   Step 1: create a NEW machine from the repo, or add it to an EXISTING one.
//   Create branch: (2) where to run: Imbue Cloud, this computer, or your own
//     cloud, (3) confirm -- account, a required "I trust this Template"
//     acknowledgment, optional advanced provider/region settings, and Create.
//   Add branch: (2) copy the adopt-command message (copying
//     advances), (3) pick the machine to open (full page) -- or, in the modal,
//     just paste it into the machine you are already in.
//
// A create that raises the question of setting a master password (a
// workspace that is not on Imbue Cloud, with backups, under an account that
// has none) asks it in a dialog first, as the create form does.
//
// One stepper, two shells: the Shell floats it as a modal over a live machine
// when ?workspace= is present (the add branch then targets THAT machine, and
// "Create a new workspace" hands off to the full page -- creating is a bigger job
// than a popup should host); otherwise it is the full page.
//
// The same stepper is the install page of an App link (/install?git_url=...,
// InstallAppPage.ts), which differs where an app does:
//   Create branch: the workspace is created from the default template at the
//     version Imbue Studio pins, and the App rides the create request as its
//     own two fields; the desktop client installs it once the workspace is ready.
//   Add branch: (2) acknowledge trust and pick a running workspace, (3) the
//     desktop client installs the App there and starts the chat that sets it
//     up. Nothing is pasted, and it is always the full page.

import m from "mithril";
import { getAppContext } from "../../app-context";
import { addAppToWorkspace } from "../../models/appInstall";
import {
  fetchCreateFormDefaults,
  recoveryRoute,
  submitCreateRequest,
} from "../../models/create";
import type { LocalBackendPrerequisite } from "../../models/create";
import type { ErrorAction, UserFacingError } from "../../models/errors";
import { BackupsQuestionModel } from "../../models/masterPassword";
import { ownedWorkspaceEntries } from "../../models/sharedWithMe";
import { getPlatform } from "../../platform/current";
import type { UiWorkspaceEntry } from "../../platform/feed/messages";
import { BackupsQuestionDialog } from "../components/BackupsQuestionDialog";
import { Button, ButtonSubmit } from "../components/Button";
import { Card } from "../components/Card";
import { ErrorNotice, restartAppActions } from "../components/ErrorDisplay";
import { FormLabel, Select } from "../components/FormControls";
import { PageNarrowContainer } from "../components/Layout";
import { Icon16 } from "../components/Icon";
import { Spinner } from "../components/Spinner";
import { StatusBadge } from "../components/StatusBadge";
import { variantBesideErrors } from "../components/variantBesideErrors";
import { keyStateChipFor, livenessBadgeFor, rowClickActionFor } from "./landing-controls";
import { slowStartNotice } from "./create/ComputeNotices";
import { PRESET_TITLES, PresetCards } from "./create/PresetCards";
import { PrerequisiteNotice } from "./create/PrerequisiteNotice";
import type { PresetName } from "./create/form-model";
import { ImbueCloudSignInGate } from "./create/sign-in-gate";
import {
  CREATE_NO_RESPONSE,
  isSubmitErrorClearedByRestart,
  isSubmitErrorClearedBySignIn,
  CreateFormModel,
  SIGNED_IN_ACCOUNT_NOT_READY,
  createSubmitRefusal,
  isImbueCloudOfferedInWindow,
  isMasterPasswordRequiredRefusal,
  presetOpensAdvanced,
  regionChoiceLabel,
} from "./create/form-model";

// The chat command the add flow tells the user to paste.
//
// The LEADING SPACE is deliberate. Pasting a string that starts with "/" into
// a chat input can be taken as a slash command by the client rather than as
// message text; a space in front makes it unambiguous while still reading and
// running the same once sent.
//
// Requires the target machine to have the `use-template` skill, i.e. to have
// been created from (or updated to) a post-rename workspace template. A machine
// on an older template will not recognise it.
const ADOPT_COMMAND = " /use-template";


const ID_SEGMENT = /^(?:agent|host)-[a-f0-9]+$/i;

// A soft ease-out shared by every reveal so the motion feels consistent
// (ported from TemplateCreate.jinja's animations).
const EASE_OUT = "cubic-bezier(0.16, 1, 0.3, 1)";

/** Slide + fade an element into place, easing in gently -- played once when a
 * step's body (or the advanced panel) is first shown. */
function animateReveal(dom: Element, distance: number, duration: number): void {
  if (typeof dom.animate !== "function") return;
  dom.animate(
    [
      { opacity: 0, transform: `translateY(${distance}px)` },
      { opacity: 0.6, offset: 0.4 },
      { opacity: 1, transform: "translateY(0)" },
    ],
    { duration, easing: EASE_OUT, fill: "both" },
  );
}

/** A gentle overshoot when a step's circle fills in on completion. */
function animatePop(dom: Element): void {
  if (typeof dom.animate !== "function") return;
  dom.animate(
    [{ transform: "scale(0.8)" }, { transform: "scale(1.06)", offset: 0.6 }, { transform: "scale(1)" }],
    { duration: 420, easing: "cubic-bezier(0.34, 1.56, 0.64, 1)" },
  );
}

/** Grow a dashed divider rule out from the label side as the advanced panel
 * opens (transformOrigin set inline per side). */
function animateRule(dom: Element): void {
  if (typeof dom.animate !== "function") return;
  dom.animate(
    [
      { transform: "scaleX(0)", opacity: 0 },
      { transform: "scaleX(1)", opacity: 1 },
    ],
    { duration: 440, easing: EASE_OUT },
  );
}

/** What a repository link names: a whole workspace to create from, or one app to install. */
export type RepositoryLinkKind = "template" | "app";

/** The words of the stepper that differ between a Template link and an App link. */
interface LinkCopy {
  heading: string;
  createChoice: string;
  addChoice: string;
  sourceLabel: string;
  trustLabel: string;
  trustNote: string;
  createButton: string;
}

const LINK_COPY: Record<RepositoryLinkKind, LinkCopy> = {
  template: {
    heading: "You've opened a Template",
    createChoice: "Create a new workspace",
    addChoice: "Add to an existing workspace",
    sourceLabel: "Creating from",
    trustLabel: "I trust this Template",
    trustNote: "Templates are community content. This one has not been approved or verified by Imbue.",
    createButton: "Create from Template",
  },
  app: {
    heading: "You've opened an App",
    createChoice: "Create a new workspace with this app",
    addChoice: "Add to a workspace",
    sourceLabel: "Creating a workspace with",
    trustLabel: "I trust this App",
    trustNote: "Apps are community content. This one has not been approved or verified by Imbue.",
    createButton: "Create with this App",
  },
};

/** Adding an App to a workspace the user has: under way, done with what to say, or refused. */
type AppAdditionState =
  | { phase: "installing"; workspaceId: string; workspaceName: string }
  | { phase: "added"; workspaceId: string; workspaceName: string; message: string }
  | { phase: "failed"; workspaceName: string; error: UserFacingError };

interface StepSpec {
  number: number;
  title: string;
  target: number;
  active: boolean;
  done: boolean;
  summary: string;
  body: () => m.Children;
}

/** The stepper a repository link lands on, for the kind of repository the link names. */
export function repositoryLinkStepper(kind: RepositoryLinkKind): m.Component {
  const copy = LINK_COPY[kind];
  const model = new CreateFormModel();
  // Route-derived (re-synced each render so the modal -> full page create hand-
  // off, which keeps this component instance, is picked up).
  let routeKey = "";
  let gitUrl = "";
  let branchName = "";
  let machineAnyId: string | null = null; // set -> modal over this machine
  // Flow state (a two-variable state machine: which branch, which step is open).
  let branch: "create" | "add" | null = null;
  let activeStep = 1;
  let isAdvanced = false;
  let isMessageCopied = false;
  let isTrusted = false;
  let submitError = "";
  // The App link's add branch: the install running in (or done in, or refused by) the workspace picked.
  let appAddition: AppAdditionState | null = null;
  // Set once the page is gone, so a create a sign-in enabled does not go out from it.
  let isRemoved = false;
  // Imbue Cloud asked for in a window with no signed-in account: the gate
  // supplies one, reloads the form under it, and the create goes out on its own.
  const signInGate = new ImbueCloudSignInGate({
    model,
    isRemoved: () => isRemoved,
    create: postCreate,
    setSubmitError: (message) => {
      submitError = message;
      model.submitErrorField = "";
    },
  });
  const backupsQuestion = new BackupsQuestionModel();
  const copyTimers: ReturnType<typeof setTimeout>[] = [];
  // Which step circles have already played their completion pop, so a redraw
  // does not replay it (cleared if the step reopens).
  const poppedSteps = new Set<number>();

  // Re-probe the machine after the user installed something: only the
  // prerequisite facts move, every edit in the form stays. A failed re-probe
  // leaves the notice as it was, which is still what the machine last said.
  function checkPrerequisitesAgain(): void {
    fetchCreateFormDefaults(null, getAppContext().shell.accountId)
      .then((defaults) => {
        model.refreshPrerequisites(defaults);
        m.redraw();
      })
      .catch((error: unknown) => {
        console.error("Could not re-check the local prerequisites", error);
      });
  }

  /** The notice for one local backend's unmet prerequisite, or nothing. */
  function prerequisiteNotice(prerequisite: LocalBackendPrerequisite | null, id: string): m.Children {
    if (prerequisite === null) return null;
    return m(PrerequisiteNotice, { prerequisite, onCheckAgain: checkPrerequisitesAgain, id });
  }

  function resetFlow(start: string): void {
    branch = start === "create" || start === "add" ? start : null;
    activeStep = branch === null ? 1 : 2;
    isAdvanced = false;
    isMessageCopied = false;
    isTrusted = false;
    submitError = "";
    appAddition = null;
    model.selectedPreset = null;
  }

  /** Re-read the route so a same-route param change (the modal's create hand-off
   * to the full page) re-initializes the flow; returns false when there is no
   * repo (caller redirects to the plain create form). */
  function syncRoute(): boolean {
    const nextGitUrl = m.route.param("git_url") ?? "";
    const workspaceParam = m.route.param("workspace") ?? "";
    const start = m.route.param("start") ?? "";
    const key = `${nextGitUrl}|${workspaceParam}|${start}`;
    if (key === routeKey) return nextGitUrl !== "";
    routeKey = key;
    gitUrl = nextGitUrl;
    branchName = m.route.param("branch") ?? "";
    // An App link is always the full page: its add branch picks the workspace itself.
    machineAnyId = kind === "template" && ID_SEGMENT.test(workspaceParam) ? workspaceParam : null;
    if (gitUrl === "") return false;
    resetFlow(start);
    return true;
  }

  function isModal(): boolean {
    return machineAnyId !== null;
  }

  function machineName(): string {
    return machineAnyId !== null
      ? (getAppContext().stores.workspaces.accentEntry(machineAnyId)?.name ?? "this workspace")
      : "";
  }

  function goBack(target: number): void {
    if (activeStep <= target || model.isSubmitting) return;
    // An install under way finishes in the workspace whatever the page shows, so it is waited out here.
    if (appAddition?.phase === "installing") return;
    appAddition = null;
    activeStep = target;
  }

  // The full page vertically centers its column (PageNarrowContainer). Opening
  // the advanced panel can make the content taller than the viewport, which
  // would re-center it and yank everything upward. Freeze the column at its
  // current top BEFORE the panel grows -- switch the centering container off
  // center-alignment and compensate with a margin -- so growth pushes downward
  // instead of jumping up. Released when the panel is removed. (Ported from
  // TemplateCreate.jinja; the modal card scrolls itself, so it is exempt.)
  let isColumnPinned = false;
  function pageColumn(): HTMLElement | null {
    return (
      document.getElementById("template-content-top")?.parentElement ?? null
    );
  }
  function pinPageColumn(): void {
    if (isModal() || isColumnPinned) return;
    const column = pageColumn();
    const container = column?.parentElement;
    if (!column || !container) return;
    const before = column.getBoundingClientRect().top;
    container.style.alignItems = "flex-start";
    const after = column.getBoundingClientRect().top;
    column.style.marginTop = `${before - after}px`;
    isColumnPinned = true;
  }
  function unpinPageColumn(): void {
    if (!isColumnPinned) return;
    const column = pageColumn();
    const container = column?.parentElement;
    if (column) column.style.marginTop = "";
    if (container) container.style.alignItems = "";
    isColumnPinned = false;
  }

  function chooseBranch(name: "create" | "add"): void {
    if (branch !== name) {
      branch = name;
      isMessageCopied = false;
      model.selectedPreset = null;
      isAdvanced = false;
    }
    activeStep = 2;
  }

  // Creating a new machine is a bigger job than a popup should host, so from the
  // modal it hands off to the full page (already past the chooser, start=create,
  // no ?workspace); on the page it just advances.
  function chooseCreate(): void {
    if (isModal()) {
      const params: Record<string, string> = { git_url: gitUrl, start: "create" };
      if (branchName) params.branch = branchName;
      m.route.set(getAppContext().shell.hubRoute("/create/template"), params);
      return;
    }
    chooseBranch("create");
  }

  function doCopy(): void {
    if (isMessageCopied) return;
    navigator.clipboard?.writeText(`${ADOPT_COMMAND} ${gitUrl}`).catch(() => undefined);
    isMessageCopied = true;
    // Copying is what advances to the last step, so the message is always in
    // hand first; hold long enough that the green confirmation registers.
    copyTimers.push(
      setTimeout(() => {
        activeStep = 3;
        m.redraw();
      }, 1000),
    );
    // Reset the green after it has collapsed, so reopening step 2 is fresh.
    copyTimers.push(
      setTimeout(() => {
        isMessageCopied = false;
        m.redraw();
      }, 2200),
    );
  }

  function submitCreate(event: Event): void {
    event.preventDefault();
    if (!isTrusted) return;
    if (kind === "app") {
      // The workspace is created from the template and version the form's defaults name, as a plain create is.
      model.appGitUrl = gitUrl;
      model.appBranch = branchName;
    } else {
      model.gitUrl = gitUrl;
      model.branch = branchName;
    }
    if (model.unmetPrerequisiteForSubmit() !== null) return;
    if (model.imbueCloudNeedsAccount()) {
      signInGate.start();
      return;
    }
    if (model.isMasterPasswordQuestionRaised()) {
      askAboutBackups();
      return;
    }
    postCreate();
  }

  /** Ask whether to set a master password, and send the create once the account has answered. */
  function askAboutBackups(): void {
    backupsQuestion.ask(
      model.accountId,
      (answer) => {
        model.noteMasterPasswordAnswer(answer);
        if (!isRemoved) postCreate();
      },
      () => model.noteMasterPasswordAnswer("SET"),
    );
  }

  function postCreate(): void {
    model.isSubmitting = true;
    submitError = "";
    model.submitErrorField = "";
    void submitCreateRequest({ ...model.submitBody() }).then((result) => {
      if (
        result.status === 202 &&
        typeof result.data.operation_id === "string"
      ) {
        m.route.set(`/creating/${result.data.operation_id}`);
        return;
      }
      model.isSubmitting = false;
      if (isMasterPasswordRequiredRefusal(result)) {
        // The account's answer moved since the form read it.
        model.noteMasterPasswordUnanswered();
        askAboutBackups();
        m.redraw();
        return;
      }
      if (result.status === 0) {
        submitError = CREATE_NO_RESPONSE;
      } else {
        const error = createSubmitRefusal(result);
        // The no-account backstop: this page reached the create believing an account was signed in.
        submitError = error.redirectUrl ? SIGNED_IN_ACCOUNT_NOT_READY : error.message;
        model.submitErrorField = error.field;
      }
      m.redraw();
    });
  }

  function machineRow(entry: UiWorkspaceEntry): m.Children {
    const { shell } = getAppContext();
    const liveness = entry.liveness ?? "";
    // Badge the settled-down and transitional states; UNKNOWN stays unbadged
    // here (this page has no liveness tracker, so an unknown reading is
    // common and not actionable from a template picker).
    const isBadged = liveness === "STOPPED" || liveness === "STOPPING" || liveness === "STARTING";
    const livenessBadge =
      (entry.supports_shutdown ?? false) && isBadged ? livenessBadgeFor(liveness, entry.stop_kind ?? "") : null;
    // A cloud machine this device holds no key for, or one an operator holds
    // stopped, cannot be opened: the row says why (the chip or the badge) in
    // place of the chevron and offers no click. This page has no health
    // tracker, so the row is treated as healthy (it never routes to plain
    // recovery); the same rule decides the cursor and the click.
    const keyChip = keyStateChipFor(entry.key_state ?? "");
    const action = rowClickActionFor(entry, liveness, true);
    const isOpenable = action !== "blocked";
    return m(
      Card,
      {
        layout: "row",
        interactive: isOpenable,
        extra: `accent-spine relative overflow-hidden ${isOpenable ? "cursor-pointer" : "cursor-default"}`,
        style: `--workspace-accent: ${entry.accent};`,
        onclick: isOpenable
          ? () => {
              if (action === "recover-start") {
                const returnTo = getPlatform().workspace.addresses.entryUrl(entry.id);
                m.route.set(recoveryRoute(entry.id, returnTo, "start"));
              } else {
                shell.enterWorkspace(entry.id);
              }
            }
          : undefined,
      },
      [
        m("span", { class: "flex-1 min-w-0 truncate font-semibold text-primary pl-1" }, entry.name),
        livenessBadge === null
          ? null
          : m(StatusBadge, { "data-tooltip": livenessBadge.tooltip || undefined }, livenessBadge.label),
        keyChip === null
          ? m("span", { class: "text-tertiary shrink-0" }, m(Icon16, { name: "chevron-right" }))
          : m(
              "span",
              {
                class: "inline-flex items-center px-2 py-0.5 rounded-md type-label bg-fill-subtle text-important",
                "data-tooltip": keyChip.tooltip,
              },
              keyChip.label,
            ),
      ],
    );
  }

  function step1Body(): m.Children {
    return m("div", { class: "flex flex-col gap-3" }, [
      m(
        Button,
        { variant: "secondary", block: true, onclick: () => chooseCreate() },
        copy.createChoice,
      ),
      m(
        Button,
        {
          variant: "secondary",
          block: true,
          onclick: () => chooseBranch("add"),
        },
        isModal() ? `Add to ${machineName()}` : copy.addChoice,
      ),
    ]);
  }

  /** Whether this window's stepper offers Imbue Cloud: the card and the compute select's row go by this one answer. */
  function isImbueCloudOffered(): boolean {
    return isImbueCloudOfferedInWindow(getAppContext().shell.accountId);
  }

  function createPresetBody(): m.Children {
    return [
      // The radio group owns only the cards: the notice below it carries its
      // own controls, which are not part of the choice.
      m(
        "div",
        { role: "radiogroup", "aria-label": "Where to run your workspace" },
        m(PresetCards, {
          selectedPreset: model.selectedPreset,
          isRemoteOffered: isImbueCloudOffered(),
          onSelect: (name: PresetName) => {
            model.applyPreset(name);
            const opensAdvanced = presetOpensAdvanced(name);
            if (opensAdvanced) pinPageColumn();
            isAdvanced = opensAdvanced;
            activeStep = 3;
          },
        }),
      ),
      // The local card stays selectable: the notice says what to install so
      // the machine can run it, and "Check again" re-probes without leaving
      // the page.
      model.selectedPreset === "local"
        ? prerequisiteNotice(model.unmetPrerequisiteForLocalPreset(), "insp-local-preset-prerequisite")
        : null,
    ];
  }

  function advancedPanel(): m.Children {
    const defaults = model.defaults;
    if (defaults === null) return null;
    const regionOptions = model.regionOptions();
    return m("div", { class: "mt-4 flex flex-col gap-6" }, [
      m("div", { class: "flex items-center justify-between gap-4" }, [
        m(FormLabel, { target: "insp-launch-mode", inline: true }, "Compute provider"),
        m(
          Select,
          {
            id: "insp-launch-mode",
            name: "launch_mode",
            width: "w-48",
            value: model.launchValue,
            onchange: (event: Event) => {
              model.launchValue = (event.target as HTMLSelectElement).value;
            },
          },
          model.launchOptions(isImbueCloudOffered()).map((option) =>
            m(
              "option",
              {
                value: option.value,
                selected: model.launchValue === option.value,
                disabled: option.isDisabled,
              },
              option.label,
            ),
          ),
        ),
      ]),
      m("div", { class: "flex items-center justify-between gap-4" }, [
        m(FormLabel, { target: "insp-backup-provider", inline: true }, "Backup provider"),
        m(
          Select,
          {
            id: "insp-backup-provider",
            name: "backup_provider",
            width: "w-48",
            value: model.backupProvider,
            onchange: (event: Event) => {
              model.setBackupProvider((event.target as HTMLSelectElement).value);
            },
          },
          defaults.backup_providers.map((provider) =>
            m(
              "option",
              { value: provider, selected: model.backupProvider === provider },
              provider === "API_KEY" ? "manual" : provider.toLowerCase(),
            ),
          ),
        ),
      ]),
      regionOptions.length > 0
        ? m("div", { class: "flex items-center justify-between gap-4" }, [
            m(FormLabel, { target: "insp-region", inline: true }, "Region"),
            m(
              Select,
              {
                id: "insp-region",
                name: "region",
                width: "w-48",
                value: model.selectedRegion(),
                onchange: (event: Event) => model.setRegion((event.target as HTMLSelectElement).value),
              },
              regionOptions.map((region) =>
                m("option", { value: region, selected: region === model.selectedRegion() }, regionChoiceLabel(region)),
              ),
            ),
          ])
        : null,
    ]);
  }

  function submitErrorActions(): ErrorAction[] {
    if (!submitError) return [];
    if (isSubmitErrorClearedBySignIn(model.submitErrorField)) {
      return [{ label: "Sign in", onclick: () => signInGate.start() }];
    }
    return isSubmitErrorClearedByRestart(submitError) ? restartAppActions() : [];
  }

  /** The acknowledgment both actions wait on: the link's content is someone else's, and unverified. */
  function trustCheckbox(marginClass: string): m.Children {
    return m("label", { class: `${marginClass} flex items-center gap-3 cursor-pointer` }, [
      m("input", {
        type: "checkbox",
        class: "shrink-0",
        checked: isTrusted,
        // A create held on the emailed link goes out without asking again,
        // so withdrawing trust from it has to go through Cancel.
        disabled: model.isSubmitting,
        onchange: (event: Event) => {
          isTrusted = (event.target as HTMLInputElement).checked;
        },
      }),
      m("span", [
        m(
          "span",
          {
            class:
              "type-body font-semibold " +
              (isTrusted ? "text-primary" : "text-important"),
          },
          copy.trustLabel,
        ),
        m("span", { class: "block type-helper text-primary" }, copy.trustNote),
      ]),
    ]);
  }

  function createConfirmBody(): m.Children {
    const defaults = model.defaults;
    if (defaults === null) return m("p", { class: "type-helper text-tertiary" }, "Loading…");
    return m("form", { onsubmit: submitCreate }, [
      submitError
        ? m(
            "div",
            { class: "mb-4" },
            m(ErrorNotice, {
              id: "create-template-submit-error",
              error: { message: submitError, details: "" },
              actions: submitErrorActions(),
            }),
          )
        : null,
      m("div", { class: "mb-4" }, [
        m("p", { class: "type-label" }, copy.sourceLabel),
        m("p", { class: "type-body text-primary font-mono mt-1 break-all" }, gitUrl),
        branchName ? m("p", { class: "type-helper text-tertiary mt-1" }, `Version: ${branchName}`) : null,
      ]),
      m("div", { class: "mb-4" }, [
        m("p", { class: "type-label" }, "Account"),
        // The workspace belongs to the window's account; the titlebar's switcher is where that changes.
        m(
          "p",
          { id: "create-account", class: "type-body text-primary mt-1" },
          model.selectedAccountEmail() || "Local account (this device only)",
        ),
      ]),
      trustCheckbox("mt-6"),
      m("div", { class: "mt-8" }, [
        m(
          "button",
          {
            type: "button",
            // The label stays centered whether or not the flanking rules are
            // shown, so opening/closing never shifts it (no jump to compensate).
            class: "group w-full flex items-center justify-center gap-3 cursor-pointer bg-transparent",
            onclick: () => {
              if (isAdvanced) {
                isAdvanced = false;
              } else {
                // Freeze the centered page column BEFORE the panel grows so the
                // extra height pushes downward instead of yanking it upward.
                pinPageColumn();
                isAdvanced = true;
              }
            },
          },
          [
            isAdvanced
              ? m("span", {
                  class: "flex-1 border-t border-dashed border-default",
                  style: "transform-origin: right center;",
                  oncreate: (vnode: m.VnodeDOM) => animateRule(vnode.dom),
                })
              : null,
            m("span", { class: "flex items-center gap-1 type-helper text-tertiary group-hover:text-primary" }, [
              "Advanced settings",
              m(
                "span",
                { class: "transition-transform duration-200", style: isAdvanced ? "transform: rotate(180deg);" : "" },
                m(Icon16, { name: "chevron-down" }),
              ),
            ]),
            isAdvanced
              ? m("span", {
                  class: "flex-1 border-t border-dashed border-default",
                  style: "transform-origin: left center;",
                  oncreate: (vnode: m.VnodeDOM) => animateRule(vnode.dom),
                })
              : null,
          ],
        ),
        isAdvanced
          ? m(
              "div",
              {
                oncreate: (vnode: m.VnodeDOM) => animateReveal(vnode.dom, 12, 440),
                // Release the pin however the panel closes (toggle, step-back, or unmount).
                onremove: () => unpinPageColumn(),
              },
              advancedPanel(),
            )
          : null,
      ]),
      // Outside the collapsible panel: picking the local card lands here with
      // the panel closed, and this is where the user must learn what to install
      // before the create fails on it. The compute selector is directly above
      // when the panel is open. It covers whatever holds the button: the
      // runtime (runsc) has no selector on this page, so its need can only be
      // explained here.
      prerequisiteNotice(model.unmetPrerequisiteForSubmit(), "insp-submit-prerequisite"),
      slowStartNotice("insp-slow-start-notice", model.isSlowStartCompute()),
      m(
        "div",
        { class: "mt-6" },
        m(
          ButtonSubmit,
          {
            variant: variantBesideErrors(
              "primary",
              submitError ? [{ message: submitError, actions: submitErrorActions() }] : [],
            ),
            block: true,
            disabled: !isTrusted || model.isSubmitting || model.unmetPrerequisiteForSubmit() !== null,
          },
          model.isSubmitting ? "Creating..." : copy.createButton,
        ),
      ),
    ]);
  }

  function addCopyBody(): m.Children {
    return m("div", [
      m(
        "p",
        { class: "type-body text-secondary mb-4" },
        "You'll paste this into the chat of the workspace you want to add this Template to.",
      ),
      m(
        "div",
        {
          class:
            "copy-box flex gap-2 items-center bg-fill-subtle border border-default rounded-md px-3 py-2 " +
            "cursor-pointer transition-colors",
          style: isMessageCopied
            ? "border-color: var(--c-success); background-color: var(--c-success-surface);"
            : "",
          onclick: () => doCopy(),
        },
        [
          m("input", {
            type: "text",
            readonly: true,
            value: `${ADOPT_COMMAND} ${gitUrl}`,
            onclick: (event: Event) => (event.target as HTMLInputElement).select(),
            class: "flex-1 bg-transparent border-0 type-body text-primary font-mono outline-none",
          }),
          m(
            Button,
            {
              variant: "ghost",
              extra: "shrink-0 transition-colors duration-300",
              // The copy confirmation: the button goes solid green with white
              // "Copied" (inline style so it always wins and stays theme-aware).
              style: isMessageCopied ? "background-color: var(--c-success); color: #ffffff;" : "",
            },
            isMessageCopied ? "Copied" : "Copy",
          ),
        ],
      ),
      branchName
        ? m(
            "p",
            { class: "type-helper text-tertiary mt-2" },
            `The link's branch (${branchName}) applies only when creating a new workspace; the message above always uses the Template's published version.`,
          )
        : null,
    ]);
  }

  function addPickBody(): m.Children {
    if (isModal()) {
      return m("div", [
        m(
          "p",
          { class: "type-body text-secondary" },
          `The message is on your clipboard — paste it into ${machineName()}'s chat to get started.`,
        ),
        m(
          "div",
          { class: "mt-4" },
          m(
            Button,
            { variant: "secondary", block: true, onclick: () => getAppContext().shell.closeAppOverlay() },
            "Done",
          ),
        ),
      ]);
    }
    // Adding a template is the owner's action, so a workspace shared with the account is not offered.
    const machines = ownedWorkspaceEntries(getAppContext().stores.workspaces.workspaces).filter(
      (entry) => !(entry.is_remote ?? false) && (entry.create_attempt_state ?? "") === "",
    );
    return m("div", [
      m(
        "p",
        { class: "type-body text-secondary mb-4" },
        "It will open so you can paste the copied message into its chat.",
      ),
      machines.length > 0
        ? m("div", { class: "flex flex-col gap-1.5" }, machines.map((entry) => machineRow(entry)))
        : m("p", { class: "type-body text-secondary" }, [
            "You don't have any workspaces yet. ",
            m(
              "a",
              {
                href: "#",
                class: "text-accent hover:underline",
                onclick: (event: Event) => {
                  event.preventDefault();
                  chooseBranch("create");
                },
              },
              "Create a new one from this Template",
            ),
            " instead.",
          ]),
    ]);
  }

  /** Install the App in `entry`'s workspace and start the chat that sets it up; the last step shows how it goes. */
  function startAppAddition(entry: UiWorkspaceEntry): void {
    if (!isTrusted || appAddition?.phase === "installing") return;
    const workspaceId = entry.id;
    const workspaceName = entry.name;
    appAddition = { phase: "installing", workspaceId, workspaceName };
    activeStep = 3;
    const agentId = getAppContext().stores.workspaces.toAgentScopedId(workspaceId);
    void addAppToWorkspace(agentId, gitUrl, branchName).then((addition) => {
      if (isRemoved) return;
      appAddition = addition.isAdded
        ? { phase: "added", workspaceId, workspaceName, message: addition.message }
        : { phase: "failed", workspaceName, error: addition.error };
      m.redraw();
    });
  }

  /** A running workspace the App can be added to; pressable once the App is trusted. */
  function appTargetRow(entry: UiWorkspaceEntry): m.Children {
    return m(
      Card,
      {
        layout: "row",
        interactive: isTrusted,
        extra: `accent-spine relative overflow-hidden ${isTrusted ? "cursor-pointer" : "cursor-default opacity-60"}`,
        style: `--workspace-accent: ${entry.accent};`,
        "data-app-target": entry.id,
        onclick: isTrusted ? () => startAppAddition(entry) : undefined,
      },
      [
        m("span", { class: "flex-1 min-w-0 truncate font-semibold text-primary pl-1" }, entry.name),
        m("span", { class: "text-tertiary shrink-0" }, m(Icon16, { name: "chevron-right" })),
      ],
    );
  }

  function appAddPickBody(): m.Children {
    // Adding an app is the owner's action, and the installer runs in the workspace, so only the account's
    // own running workspaces that this device can reach are offered.
    const machines = ownedWorkspaceEntries(getAppContext().stores.workspaces.workspaces).filter(
      (entry) =>
        !(entry.is_remote ?? false) &&
        (entry.create_attempt_state ?? "") === "" &&
        (entry.key_state ?? "") === "" &&
        ((entry.liveness ?? "") === "" || entry.liveness === "RUNNING"),
    );
    return m("div", [
      m(
        "p",
        { class: "type-body text-secondary" },
        "Imbue Studio installs the app in the workspace you pick and starts a chat there to set it up with you.",
      ),
      trustCheckbox("mt-4 mb-4"),
      machines.length > 0
        ? m("div", { class: "flex flex-col gap-1.5" }, machines.map((entry) => appTargetRow(entry)))
        : m("p", { class: "type-body text-secondary" }, [
            "You don't have a running workspace. Start one, or ",
            m(
              "a",
              {
                href: "#",
                class: "text-accent hover:underline",
                onclick: (event: Event) => {
                  event.preventDefault();
                  chooseBranch("create");
                },
              },
              "create a new one with this app",
            ),
            " instead.",
          ]),
    ]);
  }

  function appAddInstallBody(): m.Children {
    const addition = appAddition;
    if (addition === null) return null;
    if (addition.phase === "installing") {
      return m("p", { id: "app-add-installing", role: "status", class: "flex items-center gap-2 type-body text-secondary" }, [
        m(Spinner, { size: "sm" }),
        `Installing in ${addition.workspaceName}… This can take a few minutes.`,
      ]);
    }
    if (addition.phase === "failed") {
      return m(ErrorNotice, {
        id: "app-add-error",
        error: addition.error,
        actions: [{ label: "Choose a workspace", onclick: () => goBack(2) }],
      });
    }
    return m("div", [
      m("p", { id: "app-add-result", class: "type-body text-secondary" }, addition.message),
      m(
        "div",
        { class: "mt-4" },
        m(
          Button,
          {
            variant: "primary",
            block: true,
            onclick: () => getAppContext().shell.enterWorkspace(addition.workspaceId),
          },
          `Open ${addition.workspaceName}`,
        ),
      ),
    ]);
  }

  function buildSteps(): StepSpec[] {
    const steps: StepSpec[] = [];
    const branchSummary =
      branch === "create"
        ? copy.createChoice
        : branch === "add"
          ? isModal()
            ? `Add to ${machineName()}`
            : copy.addChoice
          : "";
    steps.push({
      number: 1,
      title: "What would you like to do with it?",
      target: 1,
      active: activeStep === 1,
      done: activeStep > 1,
      summary: branchSummary,
      body: step1Body,
    });
    if (branch === "create") {
      const presetSummary = model.selectedPreset === null ? "" : PRESET_TITLES[model.selectedPreset];
      if (activeStep >= 2)
        steps.push({
          number: 2,
          title: "Where should it run?",
          target: 2,
          active: activeStep === 2,
          done: activeStep > 2,
          summary: presetSummary,
          body: createPresetBody,
        });
      if (activeStep >= 3)
        steps.push({
          number: 3,
          title: "Confirm and create",
          target: 3,
          active: activeStep === 3,
          done: false,
          summary: "",
          body: createConfirmBody,
        });
    } else if (branch === "add" && kind === "app") {
      if (activeStep >= 2)
        steps.push({
          number: 2,
          title: "Select a workspace",
          target: 2,
          active: activeStep === 2,
          done: activeStep > 2,
          summary: appAddition === null ? "" : appAddition.workspaceName,
          body: appAddPickBody,
        });
      if (activeStep >= 3)
        steps.push({
          number: 3,
          title: "Install the app",
          target: 3,
          active: activeStep === 3,
          done: false,
          summary: "",
          body: appAddInstallBody,
        });
    } else if (branch === "add") {
      if (activeStep >= 2)
        steps.push({
          number: 2,
          title: "Copy the message",
          target: 2,
          active: activeStep === 2,
          done: activeStep > 2,
          summary: "Message copied",
          body: addCopyBody,
        });
      if (activeStep >= 3)
        steps.push({
          number: 3,
          title: isModal() ? "Paste it into the chat" : "Select a workspace",
          target: 3,
          active: activeStep === 3,
          done: false,
          summary: "",
          body: addPickBody,
        });
    }
    return steps;
  }

  function renderStep(spec: StepSpec, isLastVisible: boolean): m.Children {
    const state = spec.active ? "active" : spec.done ? "done" : "idle";
    const connector = !isLastVisible
      ? m("span", { class: "absolute left-1/2 -translate-x-1/2 top-4 bottom-0 step-connector-line" })
      : activeStep < 3
        ? m("span", { class: "absolute left-1/2 -translate-x-1/2 step-connector-dots" })
        : null;
    return m("div", { class: "flex gap-3" }, [
      m("div", { class: "relative flex flex-col items-center self-stretch" }, [
        m(
          "span",
          {
            "data-state": state,
            class:
              "template-step-circle relative z-10 flex items-center justify-center w-8 h-8 rounded-full " +
              "type-body font-semibold shrink-0 transition-colors duration-300" +
              (spec.done ? " cursor-pointer" : ""),
            onclick: spec.done ? () => goBack(spec.target) : undefined,
            oncreate: () => {
              if (spec.done) poppedSteps.add(spec.number);
            },
            onupdate: (vnode: m.VnodeDOM) => {
              if (spec.done && !poppedSteps.has(spec.number)) {
                poppedSteps.add(spec.number);
                animatePop(vnode.dom);
              } else if (!spec.done) {
                poppedSteps.delete(spec.number);
              }
            },
          },
          String(spec.number),
        ),
        connector,
      ]),
      m("div", { class: "flex-1 pb-6 min-w-0" }, [
        m(
          "h2",
          {
            class:
              "type-heading flex items-center min-h-8 " +
              (spec.done ? "text-secondary cursor-pointer hover:underline" : "text-primary"),
            onclick: spec.done ? () => goBack(spec.target) : undefined,
          },
          spec.title,
        ),
        spec.done && spec.summary
          ? m(
              "div",
              { class: "mt-0.5 mb-2" },
              m("span", { class: "flex items-center gap-2 type-body text-secondary" }, [
                m("span", { class: "text-success shrink-0" }, m(Icon16, { name: "check" })),
                spec.summary,
              ]),
            )
          : null,
        spec.active
          ? m("div", { class: "mt-4", oncreate: (vnode: m.VnodeDOM) => animateReveal(vnode.dom, 16, 520) }, spec.body())
          : null,
      ]),
    ]);
  }

  return {
    oninit() {
      // Defaults do not depend on the route, so load them once here; the flow
      // reads route params each render via syncRoute.
      fetchCreateFormDefaults(null, getAppContext().shell.accountId)
        .then((defaults) => {
          model.applyDefaults(defaults);
          model.selectedPreset = null; // the stepper offers no default preset
          m.redraw();
        })
        .catch(() => m.redraw());
    },
    onupdate() {
      signInGate.sync();
    },
    onremove() {
      isRemoved = true;
      for (const timer of copyTimers) clearTimeout(timer);
    },
    view() {
      if (!syncRoute()) {
        // No repo to inspire from -> the plain create form is the right surface; an App link with no
        // app has nothing to install or create, so it lands on the account's home page.
        if (kind === "app") getAppContext().shell.routeToHub();
        else getAppContext().shell.routeToHub("/create");
        return null;
      }
      const steps = buildSteps();
      const body = [
        // Beside the stepper's form and not in it: the dialog is a form of its own.
        m(BackupsQuestionDialog, { model: backupsQuestion }),
        m("div", { id: "template-content-top", class: "text-center mb-8" }, [
          m("h1", { class: "type-heading-lg text-primary" }, copy.heading),
          m("p", { class: "type-body text-secondary font-mono mt-2 break-all" }, gitUrl),
        ]),
        m(
          "div",
          steps.map((spec, index) => renderStep(spec, index === steps.length - 1)),
        ),
      ];
      // The modal renders bare inside the Shell's app-overlay card (padding +
      // scroll live there); the full page uses the narrow page container.
      return isModal()
        ? m("div", body)
        : m(PageNarrowContainer, { padding: "form", maxWidth: "max-w-[720px]" }, body);
    },
  };
}

export const CreateTemplatePage: m.ClosureComponent = () => repositoryLinkStepper("template");
