// The Permissions tab's Cloud connectors section: the one switch for whether the workspace's agents load
// the connectors of their own AI accounts. The chat asks the same question the first time an agent requests a
// service the account already connects, and this is where the answer is changed afterwards.

import m from "mithril";
import type { AccountConnectorsModel } from "../../../models/accountConnectors";
import { ACCOUNT_CONNECTORS_SECTION } from "../../../models/workspacePermissions";
import { ErrorNotice } from "../../components/ErrorDisplay";
import { Notice } from "../../components/Notice";
import { renderSwitch, renderSwitchPlaceholder } from "../../components/Switch";

export const CONNECTORS_SECTION_LABEL = "Cloud connectors";

export const CONNECTORS_UNAVAILABLE_LINE =
  "The connectors setting is available while the workspace is running and up to date.";

export const CONNECTORS_SWITCH_LABEL = "Use your Claude or ChatGPT connectors";

export const CONNECTORS_RESTART_WARNING = "You must restart all existing chats for them to pick up this change.";

const SWITCH_ID = "connectors-switch";
const NOTE_ID = "connectors-note";

function connectorsSwitch(model: AccountConnectorsModel): m.Children {
  const isOn = model.isOn;
  if (isOn === null) {
    return renderSwitchPlaceholder({
      id: SWITCH_ID,
      isChecking: model.status === "loading",
      label: model.status === "loading" ? "Reading the connectors setting" : "Connectors setting unavailable",
    });
  }
  return renderSwitch({
    id: SWITCH_ID,
    isOn,
    label: CONNECTORS_SWITCH_LABEL,
    describedBy: NOTE_ID,
    isWaiting: model.isWriting,
    isDisabled: model.isWriting,
    onFlip: (isFlippedOn) => void model.flip(isFlippedOn),
  });
}

export function renderAccountConnectorsPanel(model: AccountConnectorsModel): m.Children {
  return m("section", { "data-perm-panel": ACCOUNT_CONNECTORS_SECTION, "data-status": model.status }, [
    m("h2", { class: "type-heading text-primary mb-1" }, CONNECTORS_SECTION_LABEL),
    m(
      "p",
      { class: "type-body text-secondary mb-4" },
      "A Claude or ChatGPT account can have services connected to it at its provider: claude.ai connectors " +
        "and ChatGPT apps. Unless this is turned on, this workspace's agents leave them unused and connect " +
        "services through Imbue Studio.",
    ),
    model.status === "unavailable"
      ? m(
          "p",
          { id: "connectors-unavailable", class: "type-body text-secondary mb-1", role: "status" },
          CONNECTORS_UNAVAILABLE_LINE,
        )
      : null,
    m("div", { class: "flex items-start justify-between gap-3 py-3 border-b border-subtle" }, [
      m("span", [
        m("span", { class: "type-body text-primary font-semibold" }, CONNECTORS_SWITCH_LABEL),
        m(
          "span",
          { id: NOTE_ID, class: "block type-helper text-tertiary" },
          "Each agent loads the connectors of the account it runs on, which reach services outside the " +
            "permissions granted in Studio.",
        ),
      ]),
      connectorsSwitch(model),
    ]),
    model.writeError !== null
      ? m(
          "div",
          { class: "mt-3" },
          m(ErrorNotice, { id: "connectors-write-error", error: model.writeError, workspaceAgentId: model.agentId }),
        )
      : null,
    model.isRestartNeeded
      ? m(
          Notice,
          { variant: "warn", role: "alert", id: "connectors-restart-warning", extra: "mt-4 font-semibold" },
          CONNECTORS_RESTART_WARNING,
        )
      : m(
          "p",
          { id: "connectors-restart-note", class: "type-helper text-tertiary mt-4" },
          "A change applies to chats that start or restart from then on.",
        ),
  ]);
}
