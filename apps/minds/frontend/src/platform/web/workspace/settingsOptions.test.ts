// What the web answers a workspace's settings pages, from the workspace's
// record, the account signed in to the browser, and its own constants.

import { describe, expect, it } from "vitest";
import type { SessionAccount, SessionRead } from "../account/session";
import type {
  RecordResult,
  WorkspaceRecord,
} from "../account/workspaceRecords";
import {
  DEFAULT_WORKSPACE_COLOR,
  WORKSPACE_PALETTE,
} from "../lifecycle/createColor";
import { createWebWorkspaceSettings } from "./settingsOptions";

const ID = "agent-1";

function record(overrides: Partial<WorkspaceRecord> = {}): WorkspaceRecord {
  return {
    agent_id: ID,
    host_id: "host-1",
    display_name: "Alpha",
    color: "#9fbbd3",
    provider_kind: "imbue_cloud_owner-example-com",
    hosting_device_id: null,
    device_label: "web",
    state: "active",
    destroyed_at: null,
    restored_from_host_id: null,
    encrypted_secrets: "sealed",
    revision: 3,
    created_at: "2026-11-01T00:00:00Z",
    updated_at: "2026-11-01T00:00:00Z",
    ...overrides,
  };
}

function account(email = "owner@studio.example"): SessionAccount {
  return {
    user_id: "user-1",
    email,
    is_email_verified: true,
    display_name: "Olive Owner",
    profile_picture_url: "https://pictures.example/olive.png",
  };
}

interface Scene {
  records?: RecordResult<readonly WorkspaceRecord[]>;
  /** The account as last read; null before the first read. */
  current?: SessionAccount | null;
  read?: SessionRead;
  entryLabel?: string | null;
}

function settings(scene: Scene = {}) {
  let readCount = 0;
  const made = createWebWorkspaceSettings({
    records: {
      list: () =>
        Promise.resolve(scene.records ?? { ok: true, value: [record()] }),
    },
    session: {
      current: () => (scene.current === undefined ? account() : scene.current),
      read: () => {
        readCount += 1;
        return Promise.resolve(
          scene.read ?? { kind: "SIGNED_IN", account: account() },
        );
      },
    },
    addresses: {
      get: () =>
        scene.entryLabel === null
          ? null
          : {
              hostId: "host-1",
              domain: "w.example",
              entryLabel: scene.entryLabel ?? "shell-1",
            },
    },
  });
  return { options: made.options, readCount: () => readCount };
}

describe("a workspace's settings on the web", () => {
  it("names the workspace from its record and the account from the browser's session", async () => {
    const { options, readCount } = settings();

    const answered = await options(ID);

    expect(answered).toMatchObject({
      ok: true,
      body: {
        agent_id: ID,
        host_id: "host-1",
        name: "Alpha",
        workspace_name: "Alpha",
        color: "#9fbbd3",
        has_account: true,
        account_email: "owner@studio.example",
        account_display_name: "Olive Owner",
        account_profile_picture_url: "https://pictures.example/olive.png",
        current_account: {
          user_id: "user-1",
          email: "owner@studio.example",
          display_name: "Olive Owner",
        },
        sharing_owner_absence: null,
        app_services: [],
        service_labels: { system_interface: "shell-1" },
        whole_service: "system_interface",
        grantable_email_domain: "studio.example",
      },
    });
    // The account already read is not read again.
    expect(readCount()).toBe(0);
  });

  it("offers the palette by name, in its order, and the mail providers no domain grant may name", async () => {
    const answered = await settings().options(ID);

    if (!answered.ok) throw new Error("the settings were not answered");
    expect(Object.values(answered.body.palette)).toEqual([
      ...WORKSPACE_PALETTE,
    ]);
    expect(Object.keys(answered.body.palette).slice(0, 2)).toEqual([
      "courage",
      "confusion",
    ]);
    expect(answered.body.public_email_domains).toContain("gmail.com");
  });

  it("leaves out what only a computer of the user's knows, and an app's icon", async () => {
    const answered = await settings().options(ID);

    if (!answered.ok) throw new Error("the settings were not answered");
    for (const field of [
      "is_stale",
      "is_provider_signed_out",
      "is_account_owned_provider",
      "leased_owner_email",
      "accounts",
      "ssh_command",
      "service_icons",
    ])
      expect(answered.body).not.toHaveProperty(field);
  });

  it("says where a workspace with no machine of Imbue Cloud's runs, a computer or a cloud account of the user's own, and nothing for one that has", async () => {
    const cloud = await settings().options(ID);
    expect(cloud.ok && cloud.body.run_on_other_device).toBeNull();

    const local = await settings({
      records: {
        ok: true,
        value: [
          record({ provider_kind: "docker", device_label: "Josh's laptop" }),
        ],
      },
    }).options(ID);
    expect(local.ok && local.body.run_on_other_device).toBe("Josh's laptop");

    const unnamed = await settings({
      records: {
        ok: true,
        value: [record({ provider_kind: "lima", device_label: "" })],
      },
    }).options(ID);
    expect(unnamed.ok && unnamed.body.run_on_other_device).toBe(
      "another computer",
    );

    // One on a cloud account of the user's own is on no computer, whichever made it.
    const ownCloud = await settings({
      records: {
        ok: true,
        value: [
          record({
            provider_kind: "aws_0123456789abcdef0123456789abcdef",
            device_label: "Josh's laptop",
          }),
        ],
      },
    }).options(ID);
    expect(ownCloud.ok && ownCloud.body.run_on_other_device).toBe(
      "your AWS account",
    );
  });

  it("draws a workspace with no colour in the default, and names one with no name by its id", async () => {
    const answered = await settings({
      records: {
        ok: true,
        value: [record({ color: null, display_name: "" })],
      },
    }).options(ID);

    expect(answered).toMatchObject({
      body: {
        color: DEFAULT_WORKSPACE_COLOR,
        name: ID,
        workspace_name: null,
      },
    });
  });

  it("names no shell label before the workspace's address is learned: the read of its sharing names it", async () => {
    const answered = await settings({ entryLabel: null }).options(ID);

    expect(answered).toMatchObject({ body: { service_labels: {} } });
  });

  it("lets an account at a public mail provider grant no whole domain", async () => {
    const answered = await settings({
      current: account("someone@gmail.com"),
    }).options(ID);

    expect(answered).toMatchObject({ body: { grantable_email_domain: "" } });
  });

  it("reads the account when the page has not yet, and refuses a browser that is signed out", async () => {
    const read = settings({ current: null });
    expect(await read.options(ID)).toMatchObject({
      ok: true,
      body: { account_email: "owner@studio.example" },
    });
    expect(read.readCount()).toBe(1);

    expect(
      await settings({
        current: null,
        read: { kind: "SIGNED_OUT" },
      }).options(ID),
    ).toMatchObject({ ok: false, status: 401 });
    expect(
      await settings({
        current: null,
        read: {
          kind: "UNREACHABLE",
          outcome: { status: 0, body: null, answeredBy: "nobody" },
        },
      }).options(ID),
    ).toMatchObject({ ok: false, status: 0 });
  });

  it("answers 404 for a workspace the account has no active record of, and the failure when its records cannot be read", async () => {
    expect(
      await settings({
        records: { ok: true, value: [record({ state: "destroyed" })] },
      }).options(ID),
    ).toMatchObject({ ok: false, status: 404 });
    expect(await settings().options("agent-other")).toMatchObject({
      ok: false,
      status: 404,
    });

    expect(
      await settings({
        records: {
          ok: false,
          failure: {
            kind: "REQUEST_FAILED",
            outcome: {
              status: 503,
              body: { detail: "try again" },
              answeredBy: "upstream",
            },
          },
        },
      }).options(ID),
    ).toMatchObject({ ok: false, status: 503 });
  });
});
