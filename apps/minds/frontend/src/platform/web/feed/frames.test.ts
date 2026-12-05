import { describe, expect, it } from "vitest";
import type { SessionAccount } from "../account/session";
import { resolveAccountSettings } from "../account/settingsDocument";
import { accountsFrame, updateFactsFrame, updateWindowLabel } from "./frames";

describe("the accounts frame", () => {
  const SESSION_ACCOUNT: SessionAccount = {
    user_id: "user-1",
    email: "alice@example.com",
    is_email_verified: true,
    display_name: "Alice Liddell",
    profile_picture_url: "https://pictures.example/alice-0a1b.jpg",
  };

  it("carries the name and the picture of the account the browser session is for", () => {
    expect(accountsFrame(SESSION_ACCOUNT, 3)).toEqual({
      type: "accounts",
      account_id: "user-1",
      has_accounts: true,
      accounts: [
        {
          user_id: "user-1",
          email: "alice@example.com",
          display_name: "Alice Liddell",
          profile_picture_url: "https://pictures.example/alice-0a1b.jpg",
          workspace_count: 3,
        },
      ],
      signed_out_accounts: [],
    });
  });

  it("leaves the name and the picture empty for an account that has neither", () => {
    const [entry] = accountsFrame({ ...SESSION_ACCOUNT, display_name: null, profile_picture_url: null }, 0).accounts;

    expect(entry.display_name).toBe("");
    expect(entry.profile_picture_url).toBe("");
  });

  it("lists no account for a browser with no session", () => {
    expect(accountsFrame(null, 0)).toMatchObject({ account_id: "", has_accounts: false, accounts: [] });
  });
});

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

    // No machine of a web workspace is recorded as keeping its gateway: the record is a desktop's.
    expect(frame.facts).toEqual({
      "agent-1": {
        row_state: null,
        held_settings_fingerprint: "fingerprint",
        is_machine_recreation_required: false,
      },
      "agent-2": {
        row_state: null,
        held_settings_fingerprint: "fingerprint",
        is_machine_recreation_required: false,
      },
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
