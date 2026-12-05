// The Timezone group inside Workspace settings: the zone the workspace's clock
// runs on, beside this computer's, and the one place it is changed. When the
// two differ and the user has not chosen the workspace's zone, the group offers
// the switch the titlebar pill points here for; it never switches on its own.

import m from "mithril";
import { getAppContext } from "../../../app-context";
import type { WorkspaceTimezoneData } from "../../../models/workspaceTimezone";
import { describeZoneWithLocalTime } from "../../../models/workspaceTimezone";
import { Button } from "../../components/Button";
import { FormLabel, Select } from "../../components/FormControls";
import { SectionHeader } from "../../components/Layout";
import { Notice } from "../../components/Notice";
import { Spinner } from "../../components/Spinner";

export interface TimezoneGroupAttrs {
  agentId: string;
}

interface TimezoneGroupState {
  /** The zone picked in the list and not yet saved, and the machine it was picked for. */
  draft: { agentId: string; zone: string } | null;
}

const TAKES_EFFECT_NOTE =
  "A change applies at once to programs the workspace starts from then on, scheduled routines " +
  "included. Apps and agents that are already running keep the old timezone until the workspace restarts.";

export function TimezoneGroup(): m.Component<TimezoneGroupAttrs> {
  const local: TimezoneGroupState = { draft: null };
  let shownAgentId = "";
  return {
    view(vnode) {
      const { agentId } = vnode.attrs;
      const store = getAppContext().stores.timezones;
      // A route change between machines preserves this component instance, so
      // a new machine is read here rather than in oninit. A read the
      // arrival already started is the fresh one.
      if (agentId !== shownAgentId) {
        shownAgentId = agentId;
        if (!store.isLoading(agentId)) void store.refresh(agentId);
      }
      const data = store.dataFor(agentId);
      return m("div", { id: "timezone-section", class: "max-w-md" }, [
        m(SectionHeader, "Timezone"),
        data === null
          ? renderNotYetRead(store.isLoading(agentId))
          : renderTimezone(agentId, data, local),
      ]);
    },
  };
}

function renderNotYetRead(isLoading: boolean): m.Children {
  if (isLoading) {
    return m(
      "p",
      {
        id: "timezone-loading",
        class: "type-body text-secondary flex items-center gap-2",
      },
      [m(Spinner, { size: "sm" }), "Reading the workspace's timezone…"],
    );
  }
  return m(
    "p",
    { id: "timezone-load-failed", class: "type-body text-secondary" },
    "The workspace's timezone could not be read.",
  );
}

function renderTimezone(
  agentId: string,
  data: WorkspaceTimezoneData,
  local: TimezoneGroupState,
): m.Children {
  if (!data.is_available) {
    return m(
      "p",
      { id: "timezone-unavailable", class: "type-body text-secondary" },
      "The workspace's timezone can be read and changed while the workspace is running.",
    );
  }
  const store = getAppContext().stores.timezones;
  const isSaving = store.isSaving(agentId);
  const saveError = store.saveErrorFor(agentId);
  const now = new Date();
  return [
    m(
      "p",
      { id: "timezone-current", class: "type-body text-primary" },
      describeZoneWithLocalTime(data.timezone, data.timezone_name, now),
    ),
    m(
      "p",
      { id: "timezone-source", class: "type-helper text-tertiary mt-1 mb-4" },
      data.is_chosen_by_user
        ? "You chose this timezone, so Imbue Studio will not offer to change it."
        : "Inherited from a computer. Imbue Studio offers to switch it when this computer's timezone differs.",
    ),
    data.is_switch_offered
      ? renderSwitchOffer(agentId, data, local, isSaving)
      : null,
    data.is_chosen_by_user
      ? renderFollowComputer(agentId, data, local, isSaving, now)
      : null,
    renderPicker(agentId, data, local, isSaving),
    saveError
      ? m(
          "p",
          {
            id: "timezone-error",
            class: "type-body text-important mt-2",
            role: "alert",
          },
          saveError,
        )
      : null,
    m("p", { class: "type-helper text-tertiary mt-4" }, TAKES_EFFECT_NOTE),
  ];
}

/** Change the zone; once applied, a pick left unsaved in the list no longer stands. */
function applyZone(
  agentId: string,
  zone: string | null,
  local: TimezoneGroupState,
): void {
  void getAppContext()
    .stores.timezones.setTimezone(agentId, zone)
    .then((isApplied) => {
      if (isApplied) local.draft = null;
    });
}

function renderSwitchOffer(
  agentId: string,
  data: WorkspaceTimezoneData,
  local: TimezoneGroupState,
  isSaving: boolean,
): m.Children {
  return m(Notice, { variant: "info", id: "timezone-offer", extra: "mb-4" }, [
    m(
      "p",
      { class: "type-body mb-3" },
      `This computer is on ${data.computer_timezone_name}, but the workspace runs on ${data.timezone_name}. ` +
        "Its scheduled routines, and the times its agents use, follow the workspace's timezone.",
    ),
    m("div", { class: "flex flex-wrap gap-2" }, [
      m(
        Button,
        {
          variant: "primary",
          id: "timezone-switch-btn",
          disabled: isSaving,
          onclick: () => applyZone(agentId, null, local),
        },
        `Switch to ${data.computer_timezone_name}`,
      ),
      m(
        Button,
        {
          variant: "secondary",
          id: "timezone-keep-btn",
          disabled: isSaving,
          onclick: () => applyZone(agentId, data.timezone, local),
        },
        `Keep ${data.timezone_name}`,
      ),
    ]),
  ]);
}

function renderFollowComputer(
  agentId: string,
  data: WorkspaceTimezoneData,
  local: TimezoneGroupState,
  isSaving: boolean,
  now: Date,
): m.Children {
  if (!data.computer_timezone) return null;
  return m("div", { id: "timezone-follow", class: "mb-4" }, [
    data.is_different_from_computer
      ? m(
          "p",
          {
            id: "timezone-differs-note",
            class: "type-body text-secondary mb-2",
          },
          `This computer is on ${describeZoneWithLocalTime(data.computer_timezone, data.computer_timezone_name, now)}.`,
        )
      : null,
    m(
      Button,
      {
        variant: "secondary",
        id: "timezone-follow-btn",
        disabled: isSaving,
        onclick: () => applyZone(agentId, null, local),
      },
      "Follow this computer's timezone",
    ),
  ]);
}

function renderPicker(
  agentId: string,
  data: WorkspaceTimezoneData,
  local: TimezoneGroupState,
  isSaving: boolean,
): m.Children {
  const draft = local.draft?.agentId === agentId ? local.draft.zone : null;
  const pickedZone = draft ?? data.selected_timezone_choice;
  return m("div", [
    m(
      FormLabel,
      { target: "timezone-select" },
      "Choose a timezone for this workspace",
    ),
    m("div", { class: "flex items-center gap-2 mt-1" }, [
      m(
        Select,
        {
          id: "timezone-select",
          name: "timezone",
          width: "flex-1 min-w-0",
          disabled: isSaving,
          onchange: (event: Event) => {
            local.draft = {
              agentId,
              zone: (event.target as HTMLSelectElement).value,
            };
          },
        },
        [
          data.timezone
            ? null
            : m(
                "option",
                { value: "", selected: pickedZone === "" },
                "Unknown",
              ),
          ...data.timezone_choices.map((choice) =>
            m(
              "option",
              { value: choice.zone, selected: choice.zone === pickedZone },
              choice.label,
            ),
          ),
        ],
      ),
      m(
        Button,
        {
          variant: "secondary",
          id: "timezone-save-btn",
          disabled:
            isSaving ||
            draft === null ||
            draft === "" ||
            (draft === data.selected_timezone_choice && data.is_chosen_by_user),
          onclick: () => {
            if (draft === null || draft === "") return;
            applyZone(agentId, draft, local);
          },
        },
        "Save",
      ),
      isSaving
        ? m("span", { class: "type-section text-secondary" }, "Saving...")
        : null,
    ]),
  ]);
}
