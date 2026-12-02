import { describe, expect, it } from "vitest";
import { resolveAccountSettings } from "../account/settingsDocument";
import { updateFactsFrame, updateWindowLabel } from "./frames";

describe("the update facts frame", () => {
  it("words the window as a person reads a clock", () => {
    expect(updateWindowLabel(2, 5)).toBe("2:00 AM-5:00 AM");
    expect(updateWindowLabel(0, 12)).toBe("12:00 AM-12:00 PM");
    expect(updateWindowLabel(22, 23)).toBe("10:00 PM-11:00 PM");
  });

  it("names every workspace as one whose update state is read through its own routes", () => {
    const frame = updateFactsFrame(
      ["agent-1", "agent-2"],
      resolveAccountSettings({ auto_update_workspaces: true }),
      "fingerprint",
    );

    expect(frame.facts).toEqual({
      "agent-1": { row_state: null, held_settings_fingerprint: "fingerprint" },
      "agent-2": { row_state: null, held_settings_fingerprint: "fingerprint" },
    });
    expect(frame).toMatchObject({
      type: "workspace_update_facts",
      update_window: "2:00 AM-5:00 AM",
      update_window_start_hour: 2,
      update_window_end_hour: 5,
      is_auto_update_enabled: true,
    });
  });
});
