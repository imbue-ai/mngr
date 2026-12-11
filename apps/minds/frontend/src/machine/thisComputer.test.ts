import { describe, expect, it } from "vitest";
import { NO_COMPUTER, folderSyncRowsOf, thisComputerFrom } from "./thisComputer";

describe("this computer, as it answers who it is", () => {
  it("reads its device id and home directory, and what it can do for a workspace", () => {
    const computer = thisComputerFrom({
      device_id: "host-here",
      hostname: "kims-laptop",
      home_dir: "/home/kim",
      is_command_execution_enabled: true,
      is_folder_sync_supported: true,
      account_choosing_sign_in_services: ["google-gmail", 7],
    });

    expect(computer).toEqual({
      deviceId: "host-here",
      homeDirectory: "/home/kim",
      isCommandExecutionAllowed: true,
      isFolderSyncSupported: true,
      accountChoosingSignInServices: ["google-gmail"],
    });
  });

  it("reads a fact an answer does not carry as one the computer has none of", () => {
    expect(thisComputerFrom({})).toEqual(NO_COMPUTER);
    expect(
      thisComputerFrom({ device_id: 7, is_folder_sync_supported: "yes", account_choosing_sign_in_services: "all" }),
    ).toEqual(NO_COMPUTER);
  });

  it("reads a read nobody answered as no computer", () => {
    expect(thisComputerFrom(null)).toEqual(NO_COMPUTER);
  });
});

describe("the folder syncs of an answer", () => {
  it("are its rows, each with the path it is for", () => {
    const rows = [{ path: "/home/kim/notes", sync: null, overlap_warning: "" }];

    expect(folderSyncRowsOf({ rows })).toEqual(rows);
  });

  it("are none for an answer that lists none, and for a row with no path", () => {
    expect(folderSyncRowsOf({})).toEqual([]);
    expect(folderSyncRowsOf(null)).toEqual([]);
    expect(folderSyncRowsOf({ rows: [{ sync: null }, "notes"] })).toEqual([]);
  });
});
