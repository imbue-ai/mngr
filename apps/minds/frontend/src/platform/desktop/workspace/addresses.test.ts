import { describe, expect, it } from "vitest";
import { createDesktopAddresses } from "./addresses";

const FORWARD_ORIGIN = "https://localhost:8421";

function addresses(forwardOrigin = FORWARD_ORIGIN) {
  return createDesktopAddresses(() => forwardOrigin);
}

describe("a workspace's frame origin on the desktop", () => {
  const { isFrameOrigin } = addresses();

  it("accepts the canonical agent-keyed content origins", () => {
    expect(
      isFrameOrigin(
        "http://agent-0f3c2b71a4de49b1a2c3d4e5f6a7b8c9.localhost:8421",
      ),
    ).toBe(true);
    expect(
      isFrameOrigin(
        "http://system_interface-x1y2.agent-0f3c2b71a4de49b1a2c3d4e5f6a7b8c9.localhost:8421",
      ),
    ).toBe(true);
  });

  it("still accepts a legacy host-keyed origin awaiting the redirect heal", () => {
    expect(
      isFrameOrigin(
        "http://host-0f3c2b71a4de49b1a2c3d4e5f6a7b8c9.localhost:8421",
      ),
    ).toBe(true);
  });

  it("rejects origins outside the workspace families", () => {
    expect(isFrameOrigin("http://localhost:8420")).toBe(false);
    expect(isFrameOrigin("https://evil-agent-abc.example.com")).toBe(false);
    expect(isFrameOrigin("https://agent-abc.localhost.example.com")).toBe(
      false,
    );
    expect(isFrameOrigin("null")).toBe(false);
  });
});

describe("an app's address on the desktop", () => {
  it("names the app's address under the workspace's own origin, and nothing without a label or a forward", () => {
    expect(addresses().appUrl("agent-aa11", "reading-list-k3j9x2ab")).toBe(
      "https://reading-list-k3j9x2ab.agent-aa11.localhost:8421/",
    );
    expect(addresses().appUrl("agent-aa11", "")).toBeNull();
    expect(
      addresses("").appUrl("agent-aa11", "reading-list-k3j9x2ab"),
    ).toBeNull();
  });
});

describe("a workspace's entry, tab and frame addresses on the desktop", () => {
  it("enters through the forward's goto path, on the app's own origin", () => {
    expect(addresses().entryUrl("agent-aa11")).toBe("/goto/agent-aa11/");
  });

  it("opens a tab of its own on the forward's origin, and on the app's own when the forward is not known", () => {
    expect(addresses().tabUrl("agent-aa11")).toBe(
      "https://localhost:8421/goto/agent-aa11/",
    );
    expect(addresses("").tabUrl("agent-aa11")).toBe("/goto/agent-aa11/");
  });

  it("loads the frame through the bridge, with a popout's window riding inside the entry address", () => {
    expect(addresses().frameUrl("agent-aa11", null, false)).toBe(
      "/forward-bridge?next=" + encodeURIComponent("/goto/agent-aa11/"),
    );
    expect(addresses().frameUrl("agent-aa11", "win-0123", true)).toBe(
      "/forward-bridge?next=" +
        encodeURIComponent(
          "/goto/agent-aa11/?next=" +
            encodeURIComponent("/?solo=win-0123&reopened=1"),
        ),
    );
  });
});

describe("the workspace an address reaches on the desktop", () => {
  const { workspaceIdOf } = addresses();

  it("reads every address it builds back to its workspace", () => {
    const built = addresses();
    expect(workspaceIdOf(built.entryUrl("agent-cd34"))).toBe("agent-cd34");
    expect(workspaceIdOf(built.tabUrl("agent-cd34"))).toBe("agent-cd34");
    expect(workspaceIdOf(built.frameUrl("agent-cd34", null, false))).toBe(
      "agent-cd34",
    );
    expect(workspaceIdOf(built.appUrl("agent-cd34", "notes-1") ?? "")).toBe(
      "agent-cd34",
    );
  });

  it("reads a workspace's own origin, an entry path with or without its slash, and the old wrapper", () => {
    expect(workspaceIdOf("http://web.host-ab12.localhost:8421/x")).toBe(
      "host-ab12",
    );
    expect(workspaceIdOf("/goto/host-ab12")).toBe("host-ab12");
    expect(workspaceIdOf("/goto/host-ab12/?next=%2F")).toBe("host-ab12");
    expect(workspaceIdOf("/_chrome?agent=agent-cd34")).toBe("agent-cd34");
  });

  it("answers null for an address that is no workspace's", () => {
    expect(workspaceIdOf("")).toBeNull();
    expect(workspaceIdOf("/settings")).toBeNull();
    expect(workspaceIdOf("/workspace/agent-cd34")).toBeNull();
    expect(workspaceIdOf("/workspace/agent-cd34/options?tab=share")).toBeNull();
    expect(workspaceIdOf("http://evil.example/gotoevil/host-ab12/")).toBeNull();
  });
});
