// The Permissions tab's sections on a platform with no computer of the
// user's behind it: what a workspace may use of a computer is that computer's
// to keep and to show, so none of those sections is offered.

import { describe, expect, it, vi } from "vitest";
import {
  answerPaneRead,
  awsAvailable,
  githubAvailable,
  permissionsView,
  presentShownView,
  slackConnection,
  snapshotShowing,
} from "../../../models/workspacePermissions.testing";
import { PermissionsModel } from "../../../models/workspacePermissions";
import type { PlatformAdapter } from "../../../platform/adapter";
import type { Capabilities } from "../../../platform/capabilities";
import type { WorkspacePermissionsView } from "../../../machine/views";
import m from "mithril";
import { allText, attrsOf, platformOverJson, withAttr, withoutComputer } from "../../../testing";
import { PermissionsTab, permissionsNav } from "./PermissionsTab";

// The adapter the tab finds as the running app's.
const running = vi.hoisted(() => ({ platform: null as PlatformAdapter | null }));
vi.mock("../../../platform/current", async (importOriginal) => {
  const original = await importOriginal<typeof import("../../../platform/current")>();
  return { getPlatform: () => running.platform ?? original.getPlatform() };
});

const AGENT_ID = "agent-" + "c".repeat(8);

/** The loaded model of a pane that shows `view`, on a platform with no computer and `capabilities` given back, which is the running app's from here on. `asked` is every address the platform was asked for. */
async function loadedWithoutComputer(
  view: WorkspacePermissionsView,
  capabilities: Partial<Capabilities>,
): Promise<{ model: PermissionsModel; asked: string[] }> {
  const asked: string[] = [];
  const platform = withoutComputer(
    platformOverJson(async (url) => {
      asked.push(url);
      return answerPaneRead(url, AGENT_ID) ?? { ok: true, status: 200, body: snapshotShowing(view) };
    }),
    capabilities,
  );
  running.platform = platform;
  const model = new PermissionsModel(AGENT_ID, { platform, redraw: () => undefined, present: presentShownView });
  await model.load();
  return { model, asked };
}

/** The sections the rail lists for a loaded pane, on a platform with no computer and `capabilities` given back. */
async function sectionsWithoutComputer(capabilities: Partial<Capabilities>): Promise<{ sections: unknown[]; asked: string[] }> {
  const { model, asked } = await loadedWithoutComputer(permissionsView({ connections: [slackConnection()] }), capabilities);
  const nav = permissionsNav(model, null, () => undefined);
  return { sections: withAttr(nav, "data-perm-nav").map((entry) => attrsOf(entry)["data-perm-nav"]), asked };
}

describe("the Permissions tab's sections on a platform with no computer", () => {
  it.each([false, true])(
    "lists the workspace's connections, Add connection and Cloud connectors, and none of what a computer keeps for it (a browser to sign in with: %s)",
    async (hasServiceSignIn) => {
      const { sections, asked } = await sectionsWithoutComputer({ hasMachinePermissions: true, hasServiceSignIn });

      expect(sections).toEqual(["conn:slack:", "add-connection", "account-connectors"]);
      // The computer is asked for nothing: neither who it is, nor the grants it keeps.
      expect(asked.filter((url) => url.includes("device-grants") || url.includes("this-computer"))).toEqual([]);
    },
  );
});

/** The tab as it is drawn for `view` at `section` on a platform with no computer, after `prepare` has acted on its model. Each call of the answer draws it again. */
async function tabWithoutComputer(
  view: WorkspacePermissionsView,
  section: string,
  prepare: (model: PermissionsModel) => void = () => undefined,
  hasServiceSignIn = false,
): Promise<() => unknown> {
  const { model } = await loadedWithoutComputer(view, { hasMachinePermissions: true, hasServiceSignIn });
  prepare(model);
  const component = PermissionsTab();
  const vnode = m(component, {
    model,
    workspaceName: "alpha",
    requestedSection: section,
    onSelectSection: () => undefined,
    onReviewRequest: () => undefined,
  });
  return () => (component.view as (v: unknown) => unknown).call(component, vnode);
}

describe("Add connection on a platform with no computer", () => {
  it.each([
    [false, "Connecting asks for the service's credentials;"],
    [true, "Connecting signs you in, or asks for the service's credentials;"],
  ])("says what connecting does (a browser to sign in with: %s)", async (hasServiceSignIn, sentence) => {
    const draw = await tabWithoutComputer(
      permissionsView({ connections: [], available_connections: [awsAvailable()] }),
      "add-connection",
      () => undefined,
      hasServiceSignIn,
    );

    const intro = allText(withAttr(draw(), "data-perm-panel")[0]);

    expect(intro).toContain(sentence);
    expect(intro.includes("signs you in")).toBe(hasServiceSignIn);
  });
});

describe("the credential form on a platform with no computer", () => {
  it("says the credentials are kept for the workspace, and not on a computer the client does not have", async () => {
    const draw = await tabWithoutComputer(
      permissionsView({ connections: [], available_connections: [awsAvailable()] }),
      "add-connection",
      (model) => model.openCredentialForm("aws"),
    );

    const form = allText(withAttr(draw(), "data-perm-credential-form")[0]);

    expect(form).toContain("they are stored for this workspace, and not in this browser.");
    expect(form).not.toContain("on this computer");
  });
});

describe("GitHub's other ways to connect on a platform with no computer", () => {
  it("offers the sign-in through the GitHub app beside the token, where the client has a browser to sign in with", async () => {
    const draw = await tabWithoutComputer(
      permissionsView({ connections: [], available_connections: [githubAvailable()] }),
      "add-connection",
      (model) => model.openCredentialForm("github"),
      true,
    );

    const drawn = draw();

    expect(attrsOf(withAttr(drawn, "data-perm-connect-advanced")[0])["data-tooltip"]).toBe(
      "Advanced: connect with the Imbue Studio GitHub app or a token",
    );
    expect(withAttr(drawn, "data-perm-github-app")).toHaveLength(1);
    expect(allText(withAttr(drawn, "data-perm-github-app")[0])).not.toContain("your own browser");
  });

  it("offers the token alone where the client has no browser to sign in with", async () => {
    const draw = await tabWithoutComputer(
      permissionsView({
        connections: [],
        available_connections: [
          githubAvailable({ is_browser_supported: false, is_browser_sign_in_missing: true }),
        ],
      }),
      "add-connection",
      (model) => model.openCredentialForm("github"),
    );

    const drawn = draw();

    expect(withAttr(drawn, "data-perm-credential-form")).toHaveLength(1);
    expect(withAttr(drawn, "data-perm-github-app")).toHaveLength(0);
  });
});

describe("the disconnect copy on a platform with no computer", () => {
  it("names the computer that keeps a shared sign-in as the one the workspace runs on", async () => {
    const draw = await tabWithoutComputer(
      permissionsView({ connections: [slackConnection()], is_credential_store_shared: true }),
      "conn:slack:",
    );

    (attrsOf(withAttr(draw(), "data-perm-disconnect")[0]).onclick as () => void)();
    const asked = allText(draw());

    expect(asked).toContain("alpha shares one sign-in with every other workspace on the computer it runs on");
    expect(asked).toContain("Disconnect Slack · Default account from the computer alpha runs on?");
    expect(asked).toContain("from every workspace on that computer, including alpha.");
    expect(asked).not.toContain("this computer");
  });
});
