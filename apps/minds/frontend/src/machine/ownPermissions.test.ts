import { describe, expect, it } from "vitest";
import {
  isDeviceId,
  parseFileSharingPermission,
  parseLegacyFileSharingPermission,
  parseRemoteExecutionPermission,
  parseWorkspacePermission,
} from "./ownPermissions";
import { WORKSPACE_VERBS } from "./workspaceVerbs";

describe("a device id", () => {
  it.each(["desktop-1", "host-0123456789abcdef", "laptop.home_1"])("may be %j, which names a file safely", (value) => {
    expect(isDeviceId(value)).toBe(true);
  });

  it.each(["", "   ", "../escape", ".hidden", "a/b", "with space", "tab\there"])(
    "may not be %j, which could not name a file safely",
    (value) => {
      expect(isDeviceId(value)).toBe(false);
    },
  );
});

describe("a file-sharing grant's name", () => {
  it("is the access, the desktop and the path", () => {
    expect(parseFileSharingPermission("minds-file-server-write-host-3f9c:/Users/kim/My notes-2024")).toEqual({
      access: "WRITE",
      deviceId: "host-3f9c",
      path: "/Users/kim/My notes-2024",
    });
  });

  it.each([
    // From before grants named a desktop.
    "minds-file-server-read-/Users/kim/notes",
    "minds-file-server-read-/Users/kim/notes:/draft",
    "minds-file-server-read-host-3f9c/Users/kim/notes",
    "minds-file-server-read-host-3f9c:Users/kim/notes",
    "minds-file-server-execute-host-3f9c:/Users/kim/notes",
    "minds-file-server-read-host-3f9c",
    "minds-file-server-read- host-3f9c:/Users/kim/notes",
    "minds-file-server-read-.hidden:/Users/kim/notes",
    "minds-workspaces-read",
    "minds-api-proxy-call-agent-123",
  ])("does not read %j as a desktop's grant", (name) => {
    expect(parseFileSharingPermission(name)).toBeNull();
  });
});

// CLEANUP: drop the cases of grants from before devices with the parser they cover, once no policy
// carries a device-less file-sharing grant.
describe("a file-sharing grant's name from before grants named a desktop", () => {
  it("is the access and the path alone, and reads back as the grant", () => {
    expect(parseLegacyFileSharingPermission("minds-file-server-write-/Users/kim/My notes-2024")).toEqual({
      access: "WRITE",
      path: "/Users/kim/My notes-2024",
    });
  });

  it.each([
    "minds-file-server-read-host-3f9c:/Users/kim/notes",
    "minds-file-server-execute-/Users/kim/notes",
    "minds-file-server-read",
    "minds-workspaces-read",
  ])("does not read %j as one", (name) => {
    expect(parseLegacyFileSharingPermission(name)).toBeNull();
  });
});

describe("a remote-execution grant's name", () => {
  it("names its desktop alone for a grant of any command", () => {
    expect(parseRemoteExecutionPermission("remote-execution-host-3f9c.laptop")).toEqual({
      deviceId: "host-3f9c.laptop",
      program: null,
    });
  });

  it.each([
    ["rsync", "remote-execution-host-3f9c:rsync"],
    ["~/.studio/custom-scripts/deploy.sh", "remote-execution-host-3f9c:~/.studio/custom-scripts/deploy.sh"],
    ["/opt/homebrew/bin/gh", "remote-execution-host-3f9c:/opt/homebrew/bin/gh"],
    ["tool:with:colons", "remote-execution-host-3f9c:tool:with:colons"],
  ])("carries the program %j after the desktop", (program, name) => {
    expect(parseRemoteExecutionPermission(name)).toEqual({ deviceId: "host-3f9c", program });
  });

  it.each([
    "remote-execution-",
    "remote-execution- host-3f9c",
    "remote-execution-.hidden",
    "remote-execution-host-3f9c/extra",
    "remote-execution-host-3f9c:",
    "remote-execution-host-3f9c: rsync",
    "remote-execution-host-3f9c:rsync ",
    "remote-execution-host-3f9c:bin/tool",
    "remote-execution-host-3f9c:./tool",
    "remote-execution-host-3f9c:rsync\n",
    "minds-file-server-read-host-3f9c:/Users/kim/notes",
    "minds-workspaces-read",
    "latchkey-self-read-devices",
  ])("does not read %j as a remote-execution grant", (name) => {
    expect(parseRemoteExecutionPermission(name)).toBeNull();
  });

  it.each(["rsync", "gh", "a", "~/x", "/usr/bin/env", "name.with-dots_and:colons"])(
    "admits the bare name or rooted path %j as a program",
    (program) => {
      expect(parseRemoteExecutionPermission(`remote-execution-host-3f9c:${program}`)).toEqual({
        deviceId: "host-3f9c",
        program,
      });
    },
  );

  it.each(["", " rsync", "rsync ", "bin/tool", "./tool", "../tool", "~tool", "a\tb", "a\x00b", "-", "x".repeat(513)])(
    "refuses %j as a program: a relative path, whitespace at an end, a control character or too long a name",
    (program) => {
      expect(parseRemoteExecutionPermission(`remote-execution-host-3f9c:${program}`)).toBeNull();
    },
  );
});

describe("a Studio API grant's name", () => {
  const targetedVerb = WORKSPACE_VERBS.find((verb) => verb.isTargeted);
  const untargetedVerb = WORKSPACE_VERBS.find((verb) => !verb.isTargeted);
  if (targetedVerb === undefined || untargetedVerb === undefined)
    throw new Error("expected the verbs to hold both a targeted and an untargeted one");
  const target = "agent-" + "a".repeat(32);

  it("is a verb's own name for a grant that covers every workspace", () => {
    for (const verb of WORKSPACE_VERBS) {
      expect(parseWorkspacePermission(verb.permission)).toEqual({
        verbPermission: verb.permission,
        targetWorkspaceId: null,
      });
    }
  });

  it("is a targeted verb's name followed by the workspace it is granted for", () => {
    expect(parseWorkspacePermission(`${targetedVerb.permission}-${target}`)).toEqual({
      verbPermission: targetedVerb.permission,
      targetWorkspaceId: target,
    });
  });

  it("is matched by the verbs' names, which hold hyphens themselves", () => {
    expect(parseWorkspacePermission(`minds-workspaces-backups-export-${target}`)).toEqual({
      verbPermission: "minds-workspaces-backups-export",
      targetWorkspaceId: target,
    });
  });

  it("is not read off an untargeted verb with a workspace, a verb with nothing after it, or any other name", () => {
    expect(parseWorkspacePermission(`${untargetedVerb.permission}-${target}`)).toBeNull();
    expect(parseWorkspacePermission(`${targetedVerb.permission}-`)).toBeNull();
    expect(parseWorkspacePermission("minds-workspaces-not-a-verb")).toBeNull();
    expect(parseWorkspacePermission("minds-api-proxy-call-agent-123")).toBeNull();
    expect(parseWorkspacePermission("minds-file-server-read-host-3f9c:/Users/kim/notes")).toBeNull();
  });
});
