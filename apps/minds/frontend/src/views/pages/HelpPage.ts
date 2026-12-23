// Get-help page: "have an agent help" (spawns an in-workspace /assist chat
// via POST /help/assist) vs "report a bug" (filed through the platform's
// `bugReports`, with sticky diagnostics options). A platform with no computer
// of the user's starts no agent and collects nothing from a workspace, so
// there the page is the report alone. Port of Help.jinja onto the HelpModel.
// Launch context (workspace, assist availability, prefilled description)
// arrives via route params or a staged pending-launch from the open_help
// flow.

import m from "mithril";
import { isSharedEntry } from "../../models/sharedWithMe";
import {
  HelpModel,
  isHelpLaunchStagedFor,
  stageHelpLaunchFromRoute,
  stagedHelpLaunchWorkspace,
} from "../../models/help";
import { getAppContext } from "../../app-context";
import type { ErrorAction } from "../../models/errors";
import { getPlatform } from "../../platform/current";
import { Button } from "../components/Button";
import { cardTitleRow } from "../components/CardHead";
import { Disclosure } from "../components/Disclosure";
import { ErrorNotice } from "../components/ErrorDisplay";
import { ErrorTitle } from "../components/errorDesign";
import { Icon16 } from "../components/Icon";
import { machineVerdict } from "../components/MachineVerdict";
import { Notice } from "../components/Notice";
import { Spinner } from "../components/Spinner";
import { isPhoneLayout } from "../shell/phone";

function agentHelpNote(model: HelpModel): string {
  if (model.launch.isAssistAvailable)
    return "Opens a new chat in this workspace that diagnoses the issue and fixes what it can.";
  if (!model.launch.workspaceAgentId) return "Open a workspace to use this.";
  // The agent would start in the workspace on screen, not the one the error
  // is about.
  if (model.launch.errorWorkspaceAgentId)
    return "Not offered for an error about another workspace.";
  return "Available once this workspace is responding.";
}

function modeChoice(model: HelpModel): m.Children {
  if (model.launch.isAgentReport || !model.isAgentHelpOffered) return null;
  const isAssistAvailable = model.launch.isAssistAvailable;
  return m("div", { class: "flex flex-col gap-2 mb-4" }, [
    m(
      "label",
      {
        class: `flex items-start gap-3 ${isAssistAvailable ? "cursor-pointer" : "cursor-not-allowed opacity-50"}`,
      },
      [
        m("input", {
          type: "radio",
          name: "help-mode",
          value: "agent",
          class: "mt-1 shrink-0",
          disabled: !isAssistAvailable,
          checked: model.mode === "agent",
          onchange: () => {
            model.mode = "agent";
          },
        }),
        m("span", [
          m(
            "span",
            { class: "type-body text-primary font-semibold" },
            "Have an agent help fix the problem",
          ),
          m(
            "span",
            { class: "block type-helper text-tertiary" },
            agentHelpNote(model),
          ),
        ]),
      ],
    ),
    m("label", { class: "flex items-start gap-3 cursor-pointer" }, [
      m("input", {
        type: "radio",
        name: "help-mode",
        value: "report",
        class: "mt-1 shrink-0",
        checked: model.mode === "report",
        onchange: () => {
          model.mode = "report";
        },
      }),
      m("span", [
        m(
          "span",
          { class: "type-body text-primary font-semibold" },
          "Report a bug to Imbue",
        ),
        m(
          "span",
          { class: "block type-helper text-tertiary" },
          "We'll investigate!",
        ),
      ]),
    ]),
  ]);
}

function diagnosticsChoice(
  model: HelpModel,
  options: {
    id: string;
    label: string;
    reason: string;
    isChecked: boolean;
    onChange: (value: boolean) => void;
  },
): m.Children {
  // The reason sits under its own checkbox rather than in one block of prose at
  // the end: what a box is for is only useful next to the box.
  return m("div", { class: "flex flex-col" }, [
    m("label", { class: "flex items-center gap-2 cursor-pointer" }, [
      m("input", {
        type: "checkbox",
        id: options.id,
        class: "shrink-0",
        checked: options.isChecked,
        onchange: (event: Event) =>
          options.onChange((event.target as HTMLInputElement).checked),
      }),
      // An unticked box is the thing the warning below is about, so it carries
      // the same error colour rather than leaving the reader to match them up.
      m(
        "span",
        {
          id: `${options.id}-label`,
          class: `type-body ${options.isChecked ? "text-primary" : "text-important"}`,
        },
        options.label,
      ),
    ]),
    m("span", { class: "type-helper text-tertiary ml-6" }, options.reason),
  ]);
}

function workspaceDiagnosticsChoices(model: HelpModel): m.Children {
  // Both are collected from inside the machine, so they only make sense when
  // the report is scoped to one, on a platform that collects them.
  if (!model.isWorkspaceDiagnosticsOffered) return null;
  return [
    // "workspace logs", not "logs": Imbue Studio's own app logs (backend, Electron, and
    // their rotations) ride on every Sentry event whatever this is set to, so a
    // bare "Include logs" would promise a scope the checkbox cannot honor.
    diagnosticsChoice(model, {
      id: "help-include-logs",
      label: "Include workspace logs",
      reason: "We'll need these to diagnose the issue.",
      isChecked: model.isLogsIncluded,
      onChange: (value) => model.setLogsIncluded(value),
    }),
    diagnosticsChoice(model, {
      id: "help-include-transcript",
      label: "Include recent chats",
      reason: "We'll need these to diagnose the issue.",
      isChecked: model.isTranscriptIncluded,
      onChange: (value) => model.setTranscriptIncluded(value),
    }),
  ];
}

function withheldDiagnosticsWarning(model: HelpModel): m.Children {
  // Only when the report collects from a machine, where the boxes are actually
  // offered: otherwise there is nothing to withhold and the warning would be a
  // non-sequitur.
  if (!model.isWorkspaceDiagnosticsOffered) return null;
  const withheld = [
    model.isLogsIncluded ? null : "workspace logs",
    model.isTranscriptIncluded ? null : "recent chats",
  ].filter((name): name is string => name !== null);
  if (withheld.length === 0) return null;
  return m(
    "p",
    { id: "help-withheld-warning", class: "type-helper text-important mt-2" },
    // Naming what is missing rather than warning in the abstract: the sentence
    // has to say which box to tick to make it go away.
    `We may not be able to solve this issue without ${withheld.join(" and ")}.`,
  );
}

/** What an error's "Report a bug" attached, open and ahead of the description
 * so it reads as already filled in: the report (or, in agent mode, the
 * agent's chat) carries it whether or not it is opened. */
function attachedErrorDetails(model: HelpModel): m.Children {
  if (!model.launch.errorDetails) return null;
  return m(
    "div",
    { class: "mb-4" },
    m(
      Disclosure,
      {
        id: "help-attached-details",
        isOpen: model.isAttachedDetailsOpen,
        onToggle: () => {
          model.isAttachedDetailsOpen = !model.isAttachedDetailsOpen;
        },
        summary: m(
          "span",
          { class: "type-label text-secondary" },
          model.isAgentHelp
            ? "Details the agent will see"
            : "Details attached to this report",
        ),
      },
      machineVerdict(model.launch.errorDetails),
    ),
  );
}

function descriptionPlaceholder(model: HelpModel): string {
  if (!model.isDescriptionOptional)
    return "Describe the problem you ran into...";
  return model.isAgentHelp
    ? "Add anything else the agent should know, or just start it."
    : "Add anything else you noticed, or just send the report.";
}

function restoredReportMessage(model: HelpModel): string {
  if (model.launch.isAgentReport)
    return "We reopened the agent’s unsent report.";
  if (model.launch.errorDetails)
    return "We reopened your unsent report with its error details.";
  return "We reopened your unsent report.";
}

function RestoredReportNotice(): m.Component<{ model: HelpModel }> {
  // Mithril can reuse the page when another report arrives. Confirmation
  // belongs only to the report the user saw when they chose to start over.
  let confirmingFor: HelpModel | null = null;
  // The question and its answers replace the "Start over" button, so focus
  // moves to Cancel on the way in and back to "Start over" on the way out
  // instead of falling to the page.
  let refocusStartOver = false;
  return {
    view({ attrs: { model } }) {
      const confirming = confirmingFor === model;
      // One row in both states, tall enough for the confirmation's buttons, so
      // the form below does not move when the question replaces the sentence.
      return m(
        Notice,
        { variant: "info" },
        m("div", { class: "flex min-h-8 items-center gap-2" }, [
          m(Icon16, { name: "info", extra: "shrink-0" }),
          m(
            "span",
            { class: "flex-1 type-helper", role: "status" },
            confirming ? "Discard this report?" : restoredReportMessage(model),
          ),
          confirming
            ? [
                m(
                  Button,
                  {
                    variant: "ghost",
                    size: "xs",
                    disabled: model.isSubmitBusy,
                    oncreate: ({ dom }) => (dom as HTMLElement).focus(),
                    onclick: () => {
                      confirmingFor = null;
                      refocusStartOver = true;
                    },
                  },
                  "Cancel",
                ),
                m(
                  Button,
                  {
                    id: "help-discard-draft",
                    variant: "danger-soft",
                    size: "xs",
                    disabled: model.isSubmitBusy,
                    onclick: () => model.discardDraft(),
                  },
                  "Discard",
                ),
              ]
            : m(
                "button",
                {
                  type: "button",
                  class:
                    "shrink-0 cursor-pointer type-helper underline hover:no-underline disabled:cursor-not-allowed disabled:opacity-50 " +
                    "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent",
                  disabled: model.isSubmitBusy,
                  oncreate: ({ dom }) => {
                    if (!refocusStartOver) return;
                    refocusStartOver = false;
                    (dom as HTMLElement).focus();
                  },
                  onclick: () => {
                    confirmingFor = model;
                  },
                },
                "Start over",
              ),
        ]),
      );
    },
  };
}

export function formPhase(model: HelpModel): m.Children {
  return m("div", [
    model.isDraftRestored ? m(RestoredReportNotice, { model }) : null,
    model.launch.isAgentReport
      ? m("p", { class: "type-body text-primary mb-4" }, [
          model.launch.workspaceName
            ? m.fragment({}, [
                "An agent in workspace ",
                m(
                  "span",
                  { class: "font-semibold" },
                  model.launch.workspaceName,
                ),
                " wants to submit this report:",
              ])
            : "An agent in this workspace wants to submit this report:",
        ])
      : m(
          "p",
          { class: "type-body text-primary mb-4" },
          // With no agent to offer there is one way to help, and no choice
          // to introduce.
          model.isAgentHelpOffered
            ? "Here's how we can help:"
            : "Report it to Imbue, and we'll investigate.",
        ),
    modeChoice(model),
    attachedErrorDetails(model),
    m(
      "label",
      {
        class: "block type-label text-secondary mb-1",
        for: "help-description",
      },
      model.isDescriptionOptional
        ? [
            "Anything else to add? ",
            m("span", { class: "text-tertiary" }, "(optional)"),
          ]
        : "What happened?",
    ),
    m("textarea", {
      id: "help-description",
      rows: 4,
      class:
        "w-full rounded-md border border-default bg-surface-primary p-2 type-body text-primary",
      placeholder: descriptionPlaceholder(model),
      value: model.description,
      oninput: (event: Event) => {
        model.description = (event.target as HTMLTextAreaElement).value;
      },
    }),
    !model.isAgentHelp
      ? m("div", [
          m("div", { class: "flex flex-col gap-2 mt-4" }, [
            workspaceDiagnosticsChoices(model),
            m("label", { class: "flex items-center gap-2 cursor-pointer" }, [
              m("input", {
                type: "checkbox",
                id: "help-remote-access",
                class: "shrink-0",
                checked: model.isRemoteAccessAllowed,
                onchange: (event: Event) =>
                  model.setRemoteAccessAllowed(
                    (event.target as HTMLInputElement).checked,
                  ),
              }),
              m(
                "span",
                { class: "type-body text-primary" },
                "Allow Imbue to request remote access to help debug",
              ),
            ]),
          ]),
          withheldDiagnosticsWarning(model),
        ])
      : null,
    m(
      Button,
      {
        variant: "primary",
        block: true,
        id: "help-submit",
        extra: "mt-4",
        disabled: model.isSubmitBusy,
        onclick: () => void model.submit(),
      },
      model.isAgentHelp ? "Start agent" : "Send report",
    ),
    model.statusMessage !== null
      ? m(
          "p",
          {
            id: "help-status",
            class: `type-helper mt-2 ${model.isStatusError ? "text-important" : "text-tertiary"}`,
          },
          model.statusMessage,
        )
      : null,
  ]);
}

function loadingPhase(): m.Children {
  return m("div", { class: "p-8 text-center" }, [
    m("div", { class: "flex justify-center mb-4" }, m(Spinner, { size: "lg" })),
    m("p", { class: "type-body text-primary" }, "Starting an agent to help…"),
    m(
      "p",
      { class: "type-helper text-tertiary mt-1" },
      "Setting up a new chat in this workspace. This can take a few seconds.",
    ),
  ]);
}

/** The agent start failed: our sentence, its remedies (Try again, or Update
 * workspace for one too old to start a helper), the response behind See
 * details, and Back to report, which carries the failure into the report. */
export function agentErrorPhase(
  model: HelpModel,
  onUpdateWorkspace: () => void,
): m.Children {
  const error = model.agentError;
  if (error === null) return null;
  const actions: ErrorAction[] =
    model.agentErrorReason === "TOO_OLD"
      ? [
          {
            label: "Update workspace",
            onclick: onUpdateWorkspace,
          },
        ]
      : [
          {
            label: "Try again",
            onclick: () => void model.retryAgentHelp(),
          },
        ];
  return m("div", { class: "p-4" }, [
    // This surface exists because of the failure, so its title carries the
    // mark and the sentence under it sits flush.
    m(
      ErrorTitle,
      { typeClass: "type-heading", extra: "mb-2 justify-center" },
      "Couldn't start an agent",
    ),
    // Back to report is this page's way to report the failure, so the
    // display offers no second one.
    m(ErrorNotice, {
      id: "help-agent-error",
      error,
      actions,
      isTitleMarked: true,
      isBugReportOffered: false,
      workspaceAgentId: model.launch.workspaceAgentId || null,
      surfaceActions: [
        m(
          Button,
          {
            id: "help-back-to-report",
            variant: "secondary",
            block: true,
            onclick: () => model.backToReportFromError(),
          },
          "Back to report",
        ),
      ],
    }),
  ]);
}

export function sentPhase(model: HelpModel): m.Children {
  return m("div", { class: "p-4 text-center" }, [
    m("h2", { class: "type-heading text-primary mb-2" }, "Thanks!"),
    m(
      "p",
      { class: "type-body text-secondary mb-4" },
      "Your report was sent to Imbue.",
    ),
    model.sentEventId !== null
      ? m("div", { class: "mb-4 text-left" }, [
          m("p", { class: "type-label text-secondary mb-1" }, "Report ID"),
          // The same click-to-copy chip as the share-link: the whole box is the
          // button, and the icon flashes a check while the copy is fresh.
          m(
            "button",
            {
              id: "help-report-id",
              type: "button",
              class:
                "flex w-full items-center gap-2 rounded-md border border-default bg-fill-subtle " +
                "px-2 py-1 type-label text-primary font-mono cursor-pointer hover:bg-fill-hover " +
                "transition-colors",
              style: model.isReportIdCopied
                ? "border-color: var(--c-success); background-color: var(--c-success-surface);"
                : "",
              "aria-label": "Copy the report ID",
              onclick: () => void model.copyReportId(),
            },
            [
              m("span", { class: "truncate" }, model.sentEventId),
              m(Icon16, {
                name: model.isReportIdCopied ? "check" : "copy",
                extra: model.isReportIdCopied
                  ? "shrink-0 text-primary"
                  : "shrink-0 text-tertiary",
              }),
            ],
          ),
          m(
            "p",
            { class: "type-helper text-tertiary mt-1" },
            "Click to copy. Quote this ID when you follow up so we can find your report.",
          ),
        ])
      : null,
    m(
      Button,
      { variant: "primary", block: true, onclick: () => model.close() },
      "Done",
    ),
  ]);
}

function HelpPageComponent(): m.Component {
  let model: HelpModel | null = null;

  const openFromRoute = (): void => {
    // A newly arrived report replaces the form on screen: what it held is kept.
    model?.retainDraft();
    // A report an agent wrote reaches the page through the user's computer.
    // Where there is none, a route that carries one was written by whoever
    // wrote the link, and would be drawn as the agent's and filed under the
    // reader's account: only the workspace it names is taken.
    const isReportTakenFromRoute = getPlatform().capabilities.hasComputer;
    stageHelpLaunchFromRoute({
      workspace: m.route.param("workspace"),
      assist: m.route.param("assist"),
      ...(isReportTakenFromRoute
        ? {
            description: m.route.param("description"),
            agent_report: m.route.param("agent_report"),
            workspace_name: m.route.param("workspace_name"),
          }
        : {}),
    });
    model = new HelpModel({
      onClose: () => {
        if (!openArrivedReport()) getAppContext().shell.closeAppOverlay();
      },
      redraw: () => m.redraw(),
      accountId: getAppContext().shell.accountId,
      isWorkspaceOwned: (workspaceAgentId) => {
        const entry =
          getAppContext().shell.stores.workspaces.entryByAnyId(
            workspaceAgentId,
          );
        return entry === null || !isSharedEntry(entry);
      },
    });
  };

  // A report that arrives while this page is up is staged and routed like the
  // first one, but Mithril keeps this instance across a /help param change, so
  // oninit never sees it. Matched against the route's machine rather than taken
  // on sight: m.route.param still names the previous machine until the new
  // route resolves, and a redraw lands in between.
  const openArrivedReport = (): boolean => {
    if (!isHelpLaunchStagedFor(m.route.param("workspace"))) return false;
    openFromRoute();
    return true;
  };

  return {
    oninit: openFromRoute,
    onbeforeupdate() {
      // Anything but an idle form keeps the arrival waiting: for the form to
      // come back, or for the surface to be closed, which shows it instead.
      if (model?.isAwaitingInput) openArrivedReport();
    },
    onremove() {
      model?.retainDraft();
      model = null;
      // Left with a report still waiting (navigated away from its Thanks
      // screen, say): open Help again for it rather than leave it staged.
      const waitingFor = stagedHelpLaunchWorkspace();
      if (waitingFor !== null)
        m.route.set(
          "/help",
          waitingFor ? { workspace: waitingFor } : undefined,
        );
    },
    view() {
      const activeModel = model;
      if (activeModel === null) return null;
      let body: m.Children;
      if (activeModel.phase === "agent_loading") body = loadingPhase();
      else if (activeModel.phase === "agent_error")
        body = agentErrorPhase(activeModel, () => {
          getAppContext().shell.openUpdatesTab(
            activeModel.launch.workspaceAgentId,
          );
          activeModel.close();
        });
      else if (activeModel.phase === "sent") body = sentPhase(activeModel);
      else body = formPhase(activeModel);
      // Rendered inside the AppOverlay card (Shell), which supplies the card
      // chrome, and a close control where the card hangs from no button. The
      // title row and the scroller below it are this page's own.
      return [
        // The feed's header line: the two are one window shown two ways.
        cardTitleRow("bug", "Ran into a bug?", isPhoneLayout()),
        m("div", { class: "min-h-0 flex-1 overflow-y-auto px-6 py-5" }, body),
      ];
    },
  };
}

export const HelpPage: m.ComponentTypes = HelpPageComponent;
