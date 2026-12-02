// Settings' choice of the release channel a new workspace is created on, on a
// platform where that is the client's own to choose. Each workspace's own
// channel is changed on its Updates tab.

import m from "mithril";
import { getPlatform } from "../../../platform/current";
import { SectionHeader } from "../../components/Layout";
import { renderReleaseChannelSelect } from "../../components/ReleaseChannelSelect";

export function newWorkspaceChannelSection(): m.Children {
  const platform = getPlatform();
  const choice = platform.capabilities.hasCreateChannelChoice
    ? platform.lifecycle.creation.channelChoice
    : null;
  if (choice === null) return null;
  return m("section", { id: "settings-new-workspaces", class: "mt-8" }, [
    m(SectionHeader, "New workspaces"),
    m("div", { class: "flex items-start justify-between gap-3" }, [
      m("span", [
        m(
          "span",
          { class: "type-body text-primary font-semibold" },
          "Channel for new workspaces",
        ),
        m(
          "span",
          {
            id: "new-workspace-channel-note",
            class: "block type-helper text-tertiary",
          },
          "A workspace created from this browser starts on this release channel. Each workspace's own channel " +
            "is changed on its Updates page.",
        ),
      ]),
      renderReleaseChannelSelect({
        id: "new-workspace-channel",
        label: "Channel for new workspaces",
        value: choice.read(),
        isDisabled: false,
        onChange: (channel) => choice.write(channel),
      }),
    ]),
  ]);
}
