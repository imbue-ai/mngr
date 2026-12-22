// The select a release channel is chosen with, wherever one is: the channel
// a workspace follows, and the channel a new workspace is created on.

import m from "mithril";
import { channelLabelOf } from "../../models/settings";
import { isOneOf } from "../../platform/workspace/updateRecords";
import { RELEASE_CHANNEL_NAMES } from "../../platform/workspace/releaseChannel";
import type { ReleaseChannelName } from "../../platform/workspace/releaseChannel";
import { Select } from "./FormControls";

interface ReleaseChannelSelectOptions {
  id: string;
  /** What the select is for, read out where no visible label names it. */
  label: string;
  /** The channel in force. One this build does not know is listed as it is
   * named, so the select never shows another channel as chosen. */
  value: string;
  isDisabled: boolean;
  onChange: (channel: ReleaseChannelName) => void;
}

export function renderReleaseChannelSelect(
  options: ReleaseChannelSelectOptions,
): m.Children {
  const isValueKnown = isOneOf(RELEASE_CHANNEL_NAMES, options.value);
  return m(
    Select,
    {
      id: options.id,
      name: options.id,
      // Its own width in a row beside text, which would otherwise squeeze it until the channel's name is cut.
      width: "w-40 shrink-0",
      "aria-label": options.label,
      value: options.value,
      disabled: options.isDisabled,
      onchange: (event: Event) => {
        const chosen = (event.target as HTMLSelectElement).value;
        if (isOneOf(RELEASE_CHANNEL_NAMES, chosen) && chosen !== options.value)
          options.onChange(chosen);
      },
    },
    [
      ...RELEASE_CHANNEL_NAMES.map((channel) =>
        m("option", { value: channel }, channelLabelOf(channel)),
      ),
      isValueKnown
        ? null
        : m("option", { value: options.value }, options.value),
    ],
  );
}
