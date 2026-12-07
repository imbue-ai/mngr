import { describe, expect, it } from "vitest";
import {
  forwardedResponse,
  jsonResponse,
  workspaceStatusResponse,
} from "../../testing";
import { createDesktopWorkspaceRoutes } from "../desktop/workspace/routes";
import { desktopTransportOverFetch } from "../desktop/transport";
import type { ClientResult } from "../result";
import { createHeldSettings } from "./heldSettings";
import type { HeldSettingsSource, HeldUpdateSettings } from "./heldSettings";
import { NEWER_WORKSPACE_SENTENCE } from "./routes";

const AGENT = "agent-" + "c".repeat(8);
const SHELL = `/ui/api/passthrough/workspace/${AGENT}/system_interface`;
const STATUS = `GET ${SHELL}/api/workspace/status`;
const PUT_PROFILE = `PUT ${SHELL}/api/workspace/profile`;
const PUT_TIMEZONE = `PUT ${SHELL}/api/workspace/timezone`;
const GET_UPDATE = `GET ${SHELL}/api/workspace/update`;
const PUT_SETTINGS = `PUT ${SHELL}/api/workspace/update/settings`;

const EVERY_OPERATION = [
  "profile.write",
  "timezone.write",
  "update.read",
  "update.settings.write",
];

const SNAPSHOT = {
  snapshot_format: 1,
  account_id: "user-7",
  owner_user_id: "user-7",
  written_at: "2026-11-25T10:00:00+00:00",
  written_by: "device-1",
  keybindings: { chat: { send: ["ctrl+enter"] } },
};

const SOURCE: HeldSettingsSource = {
  profile_snapshot: SNAPSHOT,
  channel: "beta",
  feed_base_url: "https://updates.example.com",
  is_auto_update_enabled: true,
  window_start_hour: 2,
  window_end_hour: 5,
  own_auto_update: false,
  own_window_start_hour: null,
  own_window_end_hour: null,
};

/** What the account's settings say every workspace of the source's holds. */
const ACCOUNT_SETTINGS = {
  channel: "beta",
  feed_base_url: "https://updates.example.com",
  is_auto_update_enabled: true,
  window_start_hour: 2,
  window_end_hour: 5,
};

/** What a workspace that held no update settings holds once it is given the
 * source's: the account's, and the own answer its client kept for it. */
const FIRST_SETTINGS: HeldUpdateSettings = {
  ...ACCOUNT_SETTINGS,
  is_auto_update_enabled_here: false,
  window_start_hour_here: null,
  window_end_hour_here: null,
};

/** What a workspace answers a write of its update settings it took with:
 * its updates as the write left them. */
const WRITTEN_ANSWER = {
  state: { as_of: 1_800_000_000, settings: { ...FIRST_SETTINGS } },
};

const WRITTEN = { outcome: "WRITTEN", detail: "" };
const UNCHANGED = { outcome: "UNCHANGED", detail: "" };
const SKIPPED = { outcome: "SKIPPED", detail: "" };

/** A workspace that serves every route, holds `settings`, and takes whatever
 * it is sent; `overrides` replaces the answer of a request by its line. */
function workspace(
  settings: HeldUpdateSettings | null,
  overrides: Record<string, () => Response> = {},
): Record<string, () => Response> {
  return {
    [STATUS]: () => workspaceStatusResponse(EVERY_OPERATION),
    [PUT_PROFILE]: () => forwardedResponse({ is_written: true }),
    [PUT_TIMEZONE]: () =>
      forwardedResponse({ zone: "Europe/Berlin", is_written: true }),
    [GET_UPDATE]: () => forwardedResponse({ settings, schedule: null }),
    [PUT_SETTINGS]: () => forwardedResponse(WRITTEN_ANSWER),
    ...overrides,
  };
}

/** The held settings over the desktop's workspace pass-through, with every
 * request the local backend would receive recorded in the order it was sent
 * (each read of the source among them, as "source"). */
function harness(
  answers: Record<string, () => Response>,
  source: () => ClientResult<HeldSettingsSource> = () => ({
    ok: true,
    status: 200,
    body: SOURCE,
  }),
  zone = "Europe/Berlin",
) {
  const sent: string[] = [];
  const bodies = new Map<string, unknown>();
  const routes = createDesktopWorkspaceRoutes(
    desktopTransportOverFetch(async (path, init) => {
      const line = `${init?.method ?? "GET"} ${path}`;
      sent.push(line);
      if (typeof init?.body === "string")
        bodies.set(line, JSON.parse(init.body));
      const answer = answers[line];
      if (answer === undefined) throw new TypeError("Failed to fetch");
      return answer();
    }),
  );
  const held = createHeldSettings(
    routes,
    async (workspaceId) => {
      sent.push(`source ${workspaceId}`);
      return source();
    },
    () => zone,
  );
  return { held, sent, bodies };
}

describe("writing what a workspace holds of its account's settings", () => {
  it("writes the snapshot, the client's zone and the update settings into a workspace that holds none", async () => {
    const { held, sent, bodies } = harness(workspace(null));

    const write = await held.write(AGENT);

    expect(write).toEqual({
      reach: "ASKED",
      profile: WRITTEN,
      timezone: WRITTEN,
      updateSettings: WRITTEN,
      updateSettingsAnswer: WRITTEN_ANSWER,
      failureDetail: "",
    });
    expect(sent).toEqual([
      STATUS,
      `source ${AGENT}`,
      PUT_PROFILE,
      PUT_TIMEZONE,
      GET_UPDATE,
      PUT_SETTINGS,
    ]);
    expect(bodies.get(PUT_PROFILE)).toEqual(SNAPSHOT);
    expect(bodies.get(PUT_TIMEZONE)).toEqual({
      zone: "Europe/Berlin",
      is_replacing: false,
    });
    // The channel and the workspace's own answer are the source's: the
    // workspace had neither. Its own hours are left out, so it has none.
    expect(bodies.get(PUT_SETTINGS)).toEqual({
      ...ACCOUNT_SETTINGS,
      is_auto_update_enabled_here: false,
    });
  });

  it("gives a workspace that holds no settings the hours its client kept for it alone, and gives them once", async () => {
    const kept: HeldSettingsSource = {
      ...SOURCE,
      own_auto_update: true,
      own_window_start_hour: 1,
      own_window_end_hour: 4,
    };
    const first = harness(workspace(null), () => ({
      ok: true,
      status: 200,
      body: kept,
    }));
    const stored: HeldUpdateSettings = {
      ...ACCOUNT_SETTINGS,
      is_auto_update_enabled_here: null,
      window_start_hour_here: null,
      window_end_hour_here: null,
    };
    const later = harness(workspace(stored), () => ({
      ok: true,
      status: 200,
      body: kept,
    }));

    await first.held.write(AGENT);
    const laterWrite = await later.held.write(AGENT);

    expect(first.bodies.get(PUT_SETTINGS)).toEqual({
      ...ACCOUNT_SETTINGS,
      is_auto_update_enabled_here: true,
      window_start_hour_here: 1,
      window_end_hour_here: 4,
    });
    // A workspace that holds settings holds its own answer already, a
    // cleared one included: what the client kept is not written over it,
    // since the write names nothing that is the workspace's own.
    expect(laterWrite.updateSettings).toEqual(UNCHANGED);
    expect(later.bodies.get(PUT_SETTINGS)).toEqual(ACCOUNT_SETTINGS);
  });

  it("says nothing changed in a workspace that already holds all three, and sends the update settings all the same", async () => {
    const { held, sent } = harness(
      workspace(FIRST_SETTINGS, {
        [PUT_PROFILE]: () => forwardedResponse({ is_written: false }),
        [PUT_TIMEZONE]: () =>
          forwardedResponse({ zone: "America/New_York", is_written: false }),
      }),
    );

    const write = await held.write(AGENT);

    expect(write).toEqual({
      reach: "ASKED",
      profile: UNCHANGED,
      timezone: UNCHANGED,
      updateSettings: UNCHANGED,
      updateSettingsAnswer: WRITTEN_ANSWER,
      failureDetail: "",
    });
    // The workspace's route puts its own update dispatcher back on the cron
    // line with each write, so the write goes out although nothing differs.
    expect(sent).toContain(PUT_SETTINGS);
  });

  it("reports a write the workspace fails although it holds what was sent", async () => {
    const { held } = harness(
      workspace(FIRST_SETTINGS, {
        [PUT_SETTINGS]: () =>
          forwardedResponse(
            { detail: "The update settings could not be written.", code: "WRITE_FAILED" },
            500,
          ),
      }),
    );

    const write = await held.write(AGENT);

    expect(write.updateSettings.outcome).toBe("FAILED");
  });

  it("keeps the channel of a workspace that holds settings, takes the rest from the account, and leaves out all that is the workspace's own", async () => {
    const stored: HeldUpdateSettings = {
      channel: "alpha",
      feed_base_url: "https://old.example.com",
      is_auto_update_enabled: false,
      is_auto_update_enabled_here: true,
      window_start_hour: 22,
      window_end_hour: 23,
      window_start_hour_here: 9,
      window_end_hour_here: 11,
    };
    const { held, bodies } = harness(workspace(stored));

    const write = await held.write(AGENT);

    expect(write.updateSettings).toEqual(WRITTEN);
    // A field left out keeps its stored value, so an answer the owner gave
    // in another client is not wiped.
    expect(bodies.get(PUT_SETTINGS)).toEqual({
      ...ACCOUNT_SETTINGS,
      channel: "alpha",
    });
  });

  it("leaves a workspace the feed it holds when the client that opens it knows none", async () => {
    const stored: HeldUpdateSettings = { ...FIRST_SETTINGS };
    const { held, bodies } = harness(workspace(stored), () => ({
      ok: true,
      status: 200,
      body: { ...SOURCE, feed_base_url: "" },
    }));

    const write = await held.write(AGENT);

    expect(write.updateSettings).toEqual(UNCHANGED);
    expect(bodies.get(PUT_SETTINGS)).toEqual(ACCOUNT_SETTINGS);
  });

  it("gives a workspace that holds no settings no feed when its client knows none", async () => {
    const { held, bodies } = harness(workspace(null), () => ({
      ok: true,
      status: 200,
      body: { ...SOURCE, feed_base_url: "" },
    }));

    await held.write(AGENT);

    expect(bodies.get(PUT_SETTINGS)).toMatchObject({ feed_base_url: "" });
  });

  it("names nothing of a workspace's own when its account settings are current, whatever it holds of its own", async () => {
    for (const own of [
      { is_auto_update_enabled_here: null },
      { is_auto_update_enabled_here: true },
      { window_start_hour_here: 9, window_end_hour_here: 11 },
    ]) {
      const { held, bodies } = harness(
        workspace({ ...FIRST_SETTINGS, ...own }),
      );

      const write = await held.write(AGENT);

      expect(write.updateSettings).toEqual(UNCHANGED);
      expect(bodies.get(PUT_SETTINGS)).toEqual(ACCOUNT_SETTINGS);
    }
  });

  it("reads settings stored from before a workspace had hours of its own as holding none", async () => {
    const { held, bodies } = harness({
      ...workspace(null),
      [GET_UPDATE]: () =>
        forwardedResponse({
          settings: { ...ACCOUNT_SETTINGS, is_auto_update_enabled_here: null },
        }),
    });

    const write = await held.write(AGENT);

    expect(write.updateSettings).toEqual(UNCHANGED);
    expect(bodies.get(PUT_SETTINGS)).toEqual(ACCOUNT_SETTINGS);
  });

  it.each([
    [
      "names none of the operations",
      () => workspaceStatusResponse(["sharing.read"]),
    ],
    [
      "has no status route",
      () => forwardedResponse({ detail: "Not found" }, 404),
    ],
  ])(
    "sends an older template that %s nothing, and does not read the account's settings",
    async (_name, status) => {
      const { held, sent } = harness({ [STATUS]: status });

      const write = await held.write(AGENT);

      expect(write).toEqual({
        reach: "ASKED",
        profile: SKIPPED,
        timezone: SKIPPED,
        updateSettings: SKIPPED,
        failureDetail: "",
      });
      expect(sent).toEqual([STATUS]);
    },
  );

  it("writes the profile and the zone into a workspace from before it held update settings", async () => {
    const { held, sent } = harness(
      workspace(null, {
        [STATUS]: () =>
          workspaceStatusResponse([
            "profile.write",
            "timezone.write",
            "update.read",
          ]),
      }),
    );

    const write = await held.write(AGENT);

    expect(write).toEqual({
      reach: "ASKED",
      profile: WRITTEN,
      timezone: WRITTEN,
      updateSettings: SKIPPED,
      failureDetail: "",
    });
    expect(sent).toEqual([
      STATUS,
      `source ${AGENT}`,
      PUT_PROFILE,
      PUT_TIMEZONE,
    ]);
  });

  it("sends a workspace that is too new nothing but the status, whatever it names", async () => {
    const { held, sent } = harness(
      workspace(null, {
        [STATUS]: () =>
          workspaceStatusResponse(EVERY_OPERATION, { compatibility: 2 }),
      }),
    );

    const write = await held.write(AGENT);

    expect(write).toEqual({
      reach: "NEWER_WORKSPACE",
      profile: SKIPPED,
      timezone: SKIPPED,
      updateSettings: SKIPPED,
      failureDetail: NEWER_WORKSPACE_SENTENCE,
    });
    expect(sent).toEqual([STATUS]);
  });

  it("sends a workspace that could not be asked nothing, and says why", async () => {
    const { held, sent } = harness({});

    const write = await held.write(AGENT);

    expect(write).toEqual({
      reach: "NOT_REACHED",
      profile: SKIPPED,
      timezone: SKIPPED,
      updateSettings: SKIPPED,
      failureDetail: "Failed to fetch",
    });
    expect(sent).toEqual([STATUS]);
  });

  it("sends nothing more once this client's login with what carries its requests has lapsed, and says that is why", async () => {
    const notAuthenticated = (): Response =>
      jsonResponse({ error: "Not authenticated" }, 401);
    const refusedAtTheStatus = harness({ [STATUS]: notAuthenticated });
    // The status was kept from before the lapse, so the account's settings
    // are the first thing refused.
    const refusedAtTheSource = harness(workspace(null), () => ({
      ok: false,
      status: 401,
      body: { error: "Not authenticated" },
      answeredBy: "backend",
    }));

    expect(await refusedAtTheStatus.held.write(AGENT)).toEqual({
      reach: "LOGIN_LAPSED",
      profile: SKIPPED,
      timezone: SKIPPED,
      updateSettings: SKIPPED,
      failureDetail:
        "this client's login with what carries the request has lapsed",
    });
    expect(refusedAtTheStatus.sent).toEqual([STATUS]);
    expect(await refusedAtTheSource.held.write(AGENT)).toEqual({
      reach: "LOGIN_LAPSED",
      profile: SKIPPED,
      timezone: SKIPPED,
      updateSettings: SKIPPED,
      failureDetail:
        "the account's settings could not be read: Not authenticated",
    });
    expect(refusedAtTheSource.sent).toEqual([STATUS, `source ${AGENT}`]);
  });

  it("reports the workspace's refusal of the update settings, beside the parts that landed", async () => {
    const { held } = harness(
      workspace(null, {
        [PUT_SETTINGS]: () =>
          forwardedResponse(
            {
              detail: "window_start_hour and window_end_hour differ.",
              code: "INVALID_UPDATE_SETTINGS",
            },
            400,
          ),
      }),
    );

    const write = await held.write(AGENT);

    expect(write).toEqual({
      reach: "ASKED",
      profile: WRITTEN,
      timezone: WRITTEN,
      updateSettings: {
        outcome: "REFUSED",
        detail: "window_start_hour and window_end_hour differ.",
      },
      failureDetail: "window_start_hour and window_end_hour differ.",
    });
  });

  it("reports a route that fails, and never tries another way", async () => {
    const { held, sent } = harness(
      workspace(null, {
        [PUT_PROFILE]: () =>
          forwardedResponse({ detail: "Could not write the snapshot" }, 500),
      }),
    );

    const write = await held.write(AGENT);

    expect(write.profile).toEqual({
      outcome: "FAILED",
      detail: "Could not write the snapshot",
    });
    expect(write.updateSettings).toEqual(WRITTEN);
    expect(write.failureDetail).toBe("Could not write the snapshot");
    expect(sent.filter((line) => line === PUT_PROFILE)).toHaveLength(1);
  });

  it.each(["", "Etc/Unknown"])(
    "writes no snapshot when the client has none, and no zone when it names its own as %j",
    async (unknownZone) => {
      const { held, sent } = harness(
        workspace(FIRST_SETTINGS),
        () => ({
          ok: true,
          status: 200,
          body: { ...SOURCE, profile_snapshot: null },
        }),
        unknownZone,
      );

      const write = await held.write(AGENT);

      expect(write).toEqual({
        reach: "ASKED",
        profile: SKIPPED,
        timezone: SKIPPED,
        updateSettings: UNCHANGED,
        updateSettingsAnswer: WRITTEN_ANSWER,
        failureDetail: "",
      });
      expect(sent).toEqual([
        STATUS,
        `source ${AGENT}`,
        GET_UPDATE,
        PUT_SETTINGS,
      ]);
    },
  );

  it("writes only the zone when the account's settings cannot be read", async () => {
    const { held, sent } = harness(workspace(null), () => ({
      ok: false,
      status: 503,
      body: { error: "Settings storage is not configured" },
      answeredBy: "backend",
    }));

    const write = await held.write(AGENT);

    const unread = {
      outcome: "FAILED",
      detail:
        "the account's settings could not be read: Settings storage is not configured",
    };
    expect(write).toEqual({
      reach: "ASKED",
      profile: unread,
      timezone: WRITTEN,
      updateSettings: unread,
      failureDetail: unread.detail,
    });
    expect(sent).toEqual([STATUS, `source ${AGENT}`, PUT_TIMEZONE]);
  });

  it("runs once for two calls made at the same moment", async () => {
    const { held, sent } = harness(workspace(null));

    const [one, other] = await Promise.all([
      held.write(AGENT),
      held.write(AGENT),
    ]);

    expect(other).toBe(one);
    expect(sent.filter((line) => line === `source ${AGENT}`)).toHaveLength(1);
    expect(sent.filter((line) => line === PUT_PROFILE)).toHaveLength(1);
  });

  it("runs again for a call made once the first has read the account's settings, which may have changed since", async () => {
    let isFirstSourceRead = true;
    let second: Promise<unknown> | null = null;
    const { held, sent } = harness(workspace(null), () => {
      // The account's settings changed while the first write was under way.
      if (isFirstSourceRead) {
        isFirstSourceRead = false;
        second = held.write(AGENT);
      }
      return { ok: true, status: 200, body: SOURCE };
    });

    await held.write(AGENT);
    await second;

    expect(sent.filter((line) => line === `source ${AGENT}`)).toHaveLength(2);
    // One after the other: the second begins when the first has ended.
    expect(sent.lastIndexOf(`source ${AGENT}`)).toBeGreaterThan(
      sent.indexOf(PUT_SETTINGS),
    );
  });
});

const FOLLOWING_THE_ACCOUNT = { isAutoUpdateEnabledHere: null, windowHere: null };
const UPDATED_BY_HAND = { isAutoUpdateEnabledHere: false, windowHere: null };

function inOwnWindow(start: number, end: number) {
  return {
    isAutoUpdateEnabledHere: true,
    windowHere: [start, end] as const,
  };
}

describe("setting what is a workspace's own of its update settings", () => {
  it("writes the update settings alone, with the own answer and the own hours named", async () => {
    const stored = { ...FIRST_SETTINGS, channel: "alpha" };
    const { held, sent, bodies } = harness(workspace(stored));

    const write = await held.setOwnUpdateSettings(AGENT, inOwnWindow(9, 11));

    expect(write).toEqual({
      reach: "ASKED",
      profile: SKIPPED,
      timezone: SKIPPED,
      updateSettings: WRITTEN,
      updateSettingsAnswer: WRITTEN_ANSWER,
      failureDetail: "",
    });
    expect(sent).toEqual([STATUS, `source ${AGENT}`, GET_UPDATE, PUT_SETTINGS]);
    expect(bodies.get(PUT_SETTINGS)).toEqual({
      ...ACCOUNT_SETTINGS,
      channel: "alpha",
      is_auto_update_enabled_here: true,
      window_start_hour_here: 9,
      window_end_hour_here: 11,
    });
  });

  it("clears all three with null, which puts the workspace back on its account's", async () => {
    const { held, bodies } = harness(
      workspace({
        ...FIRST_SETTINGS,
        is_auto_update_enabled_here: true,
        window_start_hour_here: 9,
        window_end_hour_here: 11,
      }),
    );

    const write = await held.setOwnUpdateSettings(AGENT, FOLLOWING_THE_ACCOUNT);

    expect(write.updateSettings).toEqual(WRITTEN);
    expect(bodies.get(PUT_SETTINGS)).toEqual({
      ...ACCOUNT_SETTINGS,
      is_auto_update_enabled_here: null,
      window_start_hour_here: null,
      window_end_hour_here: null,
    });
  });

  it("says nothing changed for what the workspace already holds", async () => {
    const { held, bodies } = harness(workspace(FIRST_SETTINGS));

    const write = await held.setOwnUpdateSettings(AGENT, UPDATED_BY_HAND);

    expect(write.updateSettings).toEqual(UNCHANGED);
    expect(bodies.get(PUT_SETTINGS)).toEqual(FIRST_SETTINGS);
  });

  it("says a workspace from before it held update settings was skipped, having sent it nothing", async () => {
    const { held, sent } = harness({
      [STATUS]: () => workspaceStatusResponse(["profile.write", "update.read"]),
    });

    const write = await held.setOwnUpdateSettings(AGENT, inOwnWindow(9, 11));

    expect(write.reach).toBe("ASKED");
    expect(write.updateSettings).toEqual(SKIPPED);
    expect(write.failureDetail).toBe("");
    expect(sent).toEqual([STATUS]);
  });

  it("gives the caller a sentence to show when the workspace refuses, is too new, or cannot be reached", async () => {
    const refusing = harness(
      workspace(null, {
        [PUT_SETTINGS]: () =>
          forwardedResponse(
            { detail: "channel is a release channel's name." },
            400,
          ),
      }),
    );
    const tooNew = harness({
      [STATUS]: () =>
        workspaceStatusResponse(EVERY_OPERATION, { compatibility: 2 }),
    });
    const unreached = harness({});

    expect(
      (await refusing.held.setOwnUpdateSettings(AGENT, inOwnWindow(9, 11))).failureDetail,
    ).toBe("channel is a release channel's name.");
    expect(
      (await tooNew.held.setOwnUpdateSettings(AGENT, inOwnWindow(9, 11))).failureDetail,
    ).toBe(NEWER_WORKSPACE_SENTENCE);
    expect(
      (await unreached.held.setOwnUpdateSettings(AGENT, inOwnWindow(9, 11))).failureDetail,
    ).toBe("Failed to fetch");
  });

  it("waits for a write under way, so neither undoes the other's update settings", async () => {
    let stored: HeldUpdateSettings | null = null;
    const { held, bodies } = harness({
      ...workspace(null),
      [GET_UPDATE]: () => forwardedResponse({ settings: stored }),
      [PUT_SETTINGS]: () => {
        // The route keeps what it holds of a field a request leaves out.
        stored = {
          ...(stored ?? {
            is_auto_update_enabled_here: null,
            window_start_hour_here: null,
            window_end_hour_here: null,
          }),
          ...(bodies.get(PUT_SETTINGS) as HeldUpdateSettings),
        };
        return forwardedResponse({ ...stored });
      },
    });

    const [, own] = await Promise.all([
      held.write(AGENT),
      held.setOwnUpdateSettings(AGENT, inOwnWindow(9, 11)),
    ]);

    expect(own.updateSettings).toEqual(WRITTEN);
    expect(stored).toEqual({
      ...FIRST_SETTINGS,
      is_auto_update_enabled_here: true,
      window_start_hour_here: 9,
      window_end_hour_here: 11,
    });
  });
});

describe("moving a workspace to another release channel", () => {
  it("writes the update settings alone, with the channel named and nothing of the workspace's own", async () => {
    const stored: HeldUpdateSettings = {
      ...FIRST_SETTINGS,
      channel: "alpha",
      is_auto_update_enabled_here: true,
      window_start_hour_here: 9,
      window_end_hour_here: 11,
    };
    const { held, sent, bodies } = harness(workspace(stored));

    const write = await held.setChannel(AGENT, "stable");

    expect(write).toEqual({
      reach: "ASKED",
      profile: SKIPPED,
      timezone: SKIPPED,
      updateSettings: WRITTEN,
      updateSettingsAnswer: WRITTEN_ANSWER,
      failureDetail: "",
    });
    expect(sent).toEqual([STATUS, `source ${AGENT}`, GET_UPDATE, PUT_SETTINGS]);
    // The workspace's own answer and hours are left out, so the route keeps them.
    expect(bodies.get(PUT_SETTINGS)).toEqual({
      ...ACCOUNT_SETTINGS,
      channel: "stable",
    });
  });

  it("is not moved back by the write a client makes when it next opens the workspace", async () => {
    let stored: HeldUpdateSettings = { ...FIRST_SETTINGS, channel: "alpha" };
    const { held, bodies } = harness({
      ...workspace(null),
      [GET_UPDATE]: () => forwardedResponse({ settings: stored }),
      [PUT_SETTINGS]: () => {
        stored = { ...stored, ...(bodies.get(PUT_SETTINGS) as HeldUpdateSettings) };
        return forwardedResponse({ ...stored });
      },
    });

    await held.setChannel(AGENT, "stable");
    // The client itself is on beta, which is what a workspace with no settings is given.
    const opened = await held.write(AGENT);

    expect(opened.updateSettings).toEqual(UNCHANGED);
    expect(stored.channel).toBe("stable");
  });

  it("says nothing changed for the channel the workspace is already on", async () => {
    const { held } = harness(workspace(FIRST_SETTINGS));

    const write = await held.setChannel(AGENT, FIRST_SETTINGS.channel);

    expect(write.updateSettings).toEqual(UNCHANGED);
  });

  it("says a workspace from before it held update settings was skipped, having sent it nothing", async () => {
    const { held, sent } = harness({
      [STATUS]: () => workspaceStatusResponse(["profile.write", "update.read"]),
    });

    const write = await held.setChannel(AGENT, "stable");

    expect(write.reach).toBe("ASKED");
    expect(write.updateSettings).toEqual(SKIPPED);
    expect(sent).toEqual([STATUS]);
  });

  it("waits for a write under way, so the channel it names is the one that stands", async () => {
    let stored: HeldUpdateSettings | null = null;
    const { held, bodies } = harness({
      ...workspace(null),
      [GET_UPDATE]: () => forwardedResponse({ settings: stored }),
      [PUT_SETTINGS]: () => {
        stored = {
          ...(stored ?? {
            is_auto_update_enabled_here: null,
            window_start_hour_here: null,
            window_end_hour_here: null,
          }),
          ...(bodies.get(PUT_SETTINGS) as HeldUpdateSettings),
        };
        return forwardedResponse({ ...stored });
      },
    });

    const [, moved] = await Promise.all([
      held.write(AGENT),
      held.setChannel(AGENT, "stable"),
    ]);

    expect(moved.updateSettings).toEqual(WRITTEN);
    expect(stored).toEqual({ ...FIRST_SETTINGS, channel: "stable" });
  });
});
